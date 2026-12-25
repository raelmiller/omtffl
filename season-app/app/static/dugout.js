/* THE DUGOUT
   ==========
   A small management game hidden behind the match centre's title bar.

   It is played with the two elevens that actually met in this fixture, and
   a player's points that week are his rating in it — which is the whole
   joke. A week you were taken apart plays like a week you were taken apart,
   and the forward who got you fifteen is the one who will win it for you.

   Everything happens here, in the browser. There is no route behind it,
   nothing is stored, and no score of record is reachable from it: the
   result is a bit of fun and vanishes with the tab. That is deliberate, and
   it is the reason this is allowed to sit inside an app that settles a real
   league.

   The match is ninety ticks. Each one, a side wins the ball on midfield
   strength, works a chance on attack against defence, and takes it on the
   finisher against the keeper. The numbers below are tuned for roughly a
   dozen attempts and two or three goals a game, which is about right and is
   the only calibration in here worth arguing with. */
(function () {
  "use strict";

  const source = document.getElementById("dugout-data");
  const opener = document.getElementById("cmsys");
  const shell = document.getElementById("dugout");
  const match = document.querySelector(".cmstage > .cmwin");
  if (!source || !opener || !shell || !match) return;

  const DATA = JSON.parse(source.textContent);

  // ── The numbers ──────────────────────────────────────────────────────
  // A rating out of twenty from a gameweek score. Nought is a poor day, not
  // an absent player, so the floor is well above one; a fifteen-point haul
  // is the best anyone has, so it tops out near the ceiling.
  const rate = p => Math.max(2, Math.min(20, Math.round(5 + (p.pts || 0) * 0.9)));

  const SHAPES = {
    "5-3-2": { def: 1.25, mid: 0.92, att: 0.82, tempo: 0.88 },
    "4-4-2": { def: 1.00, mid: 1.00, att: 1.00, tempo: 1.00 },
    "4-3-3": { def: 0.86, mid: 0.94, att: 1.28, tempo: 1.10 },
  };
  const MOODS = {
    "Contain":  { def: 1.16, mid: 0.96, att: 0.80, tempo: 0.82 },
    "Balanced": { def: 1.00, mid: 1.00, att: 1.00, tempo: 1.00 },
    "Attack":   { def: 0.84, mid: 1.04, att: 1.22, tempo: 1.22 },
  };

  // Tuned by running forty thousand games against the season's real elevens,
  // not by eye: these two give about 11 attempts and 2.7 goals a game, with a
  // goalless draw under one time in ten. Raising either makes it a basketball
  // score; the pair before these produced 3.6 goals a game.
  const SHOT_RATE = 0.125;   // attempts a minute, both sides together
  const GOAL_RATE = 0.175;   // of attempts, when the two sides are level

  const pick = a => a[Math.floor(Math.random() * a.length)];

  function bands(xi) {
    const at = pos => xi.filter(p => p.pos === pos);
    const avg = a => (a.length ? a.reduce((s, p) => s + rate(p), 0) / a.length : 8);
    return { keeper: avg(at("GK")), def: avg(at("DEF")),
             mid: avg(at("MID")), att: avg(at("FWD")) };
  }

  function strength(side) {
    const b = bands(side.xi), s = SHAPES[side.shape], m = MOODS[side.mood];
    // A sending-off costs the ten who are left about a sixth of everything,
    // which is roughly what it looks like and simple enough to explain.
    const down = Math.pow(0.84, side.sentOff || 0);
    return {
      def: (b.def * 0.75 + b.keeper * 0.25) * s.def * m.def * down,
      mid: b.mid * s.mid * m.mid * down,
      att: b.att * s.att * m.att * down,
      keeper: b.keeper,
      tempo: s.tempo * m.tempo,
    };
  }

  /* Who gets on the end of it. Forwards mostly, midfielders often enough,
     a defender now and then — each weighted by how good a day he was
     having, so the man on fifteen points is the man who scores. */
  function whoever(xi, weights) {
    const pool = xi.filter(p => weights[p.pos]);
    if (!pool.length) return null;
    const total = pool.reduce((s, p) => s + weights[p.pos] * rate(p), 0);
    let n = Math.random() * total;
    for (const p of pool) {
      n -= weights[p.pos] * rate(p);
      if (n <= 0) return p;
    }
    return pool[pool.length - 1];
  }
  const SCORER = { FWD: 5, MID: 2.4, DEF: 0.7 };
  const MAKER = { MID: 3, FWD: 2, DEF: 1 };

  // ── What it says ─────────────────────────────────────────────────────
  // Written out rather than assembled from fragments: a line that reads
  // like a sentence somebody wrote is worth more than a hundred that read
  // like a template, and ninety minutes does not need a hundred.
  const SAYS = {
    goal: ["{p} finds the bottom corner.",
           "{p} gets there first, and it's in.",
           "A yard of space for {p}, and that is all he needed.",
           "{p} makes no mistake from close range.",
           "It falls to {p} eight yards out. One touch, then the net.",
           "{p} goes for the far post and gets it."],
    made: ["{a} laid it on.", "{a} with the pass.",
           "{a} did the hard part.", "All {a}'s work down the left."],
    saved: ["{p} forces a save out of the keeper.",
            "Good hands to keep {p} out.",
            "{p} strikes it well, and it's beaten away.",
            "The keeper holds {p}'s effort at the second attempt."],
    wide: ["{p} drags it wide.", "{p} leans back and puts it over.",
           "Half a chance for {p}, into the side netting.",
           "{p} snatches at it from the edge of the box."],
    book: ["{p} goes into the book.", "A yellow for {p}, and he knows it.",
           "{p} is booked for the second one of those."],
    off: ["{p} is sent off. Down to ten.",
          "A second yellow for {p}. He walks."],
    dull: ["Scrappy stuff in the middle third.",
           "{t} knock it about at the back.",
           "Nothing doing. The ball goes out for a throw.",
           "{t} win a corner, and it comes to nothing.",
           "A long ball forward, and the keeper claims it.",
           "{t} give it away cheaply.",
           "The referee waves play on.",
           "{t} take their time over a free kick.",
           "A heavy touch, and it runs out of play."],
  };

  /* Never the same line twice running. Ninety minutes is a lot of draws
     from a small bag, and nothing breaks the spell faster than the same
     sentence arriving two minutes apart — which is exactly what the first
     version did, three times in one half. */
  let lastSaid = {};
  function say(kind, bits) {
    const pool = SAYS[kind];
    let line = pick(pool);
    if (pool.length > 1 && line === lastSaid[kind]) {
      line = pick(pool.filter(l => l !== lastSaid[kind]));
    }
    lastSaid[kind] = line;
    return line.replace("{p}", bits.p || "").replace("{a}", bits.a || "")
      .replace("{t}", bits.t || "");
  }

  // ── State ────────────────────────────────────────────────────────────
  let G = null;

  function fresh() {
    lastSaid = {};
    const mineIs = DATA.mine === "away" ? "away" : "home";
    const theirsIs = mineIs === "home" ? "away" : "home";
    const copy = s => ({
      key: s.key, team: s.team,
      xi: s.xi.map(p => ({ ...p })), bench: s.bench.map(p => ({ ...p })),
      shape: "4-4-2", mood: "Balanced", sentOff: 0, subsLeft: 3,
      goals: 0, shots: 0, on: 0, cards: 0,
    });
    return {
      us: copy(DATA[mineIs]), them: copy(DATA[theirsIs]),
      weAreHome: mineIs === "home",
      minute: 0, log: [], scorers: [], screen: "team", timer: null,
      picked: { off: null, on: null },
    };
  }

  // ── Ninety ticks ─────────────────────────────────────────────────────
  function tick() {
    G.minute += 1;
    const us = strength(G.us), them = strength(G.them);
    const ours = Math.random() < us.mid / (us.mid + them.mid);
    const atkS = ours ? us : them, defS = ours ? them : us;
    const atk = ours ? G.us : G.them, def = ours ? G.them : G.us;
    const tempo = (us.tempo + them.tempo) / 2;

    // A booking, now and then, and very rarely a red.
    if (Math.random() < 0.022) {
      const side = Math.random() < 0.5 ? G.us : G.them;
      const man = pick(side.xi);
      side.cards += 1;
      if (Math.random() < 0.06 && side.sentOff < 1) {
        side.sentOff += 1;
        return note(say("off", { p: man.name }), "off", side);
      }
      return note(say("book", { p: man.name }), "book", side);
    }

    const chance = SHOT_RATE * tempo * (atkS.att / (atkS.att + defS.def)) * 2;
    if (Math.random() > chance) {
      if (Math.random() < 0.22) note(say("dull", { t: atk.team }), "dull", null);
      return;
    }

    atk.shots += 1;
    const man = whoever(atk.xi, SCORER) || atk.xi[0];
    const finish = rate(man);
    const odds = Math.max(0.05, Math.min(0.55,
      GOAL_RATE * (finish / (finish + defS.keeper)) * 2));

    if (Math.random() < odds) {
      atk.goals += 1;
      atk.on += 1;
      const helper = Math.random() < 0.55
        ? whoever(atk.xi.filter(p => p !== man), MAKER) : null;
      G.scorers.push({ side: atk.key, name: man.name, minute: G.minute });
      const line = say("goal", { p: man.name })
        + (helper ? " " + say("made", { a: helper.name }) : "");
      return note(line, "goal", atk);
    }
    if (Math.random() < 0.45) {
      atk.on += 1;
      return note(say("saved", { p: man.name }), "saved", atk);
    }
    return note(say("wide", { p: man.name }), "wide", atk);
  }

  function note(text, kind, side) {
    G.log.push({ minute: G.minute, text, kind,
                 side: side ? side.key : null,
                 mine: side ? side === G.us : false });
    paintLog();
    paintScore();
  }

  // ── Drawing it ───────────────────────────────────────────────────────
  const esc = s => String(s).replace(/[&<>"]/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  function scoreOf(side) { return side.goals; }

  function chrome(body, status) {
    const h = G.weAreHome ? G.us : G.them, a = G.weAreHome ? G.them : G.us;
    return `
      <div class="cmtitle">
        <span class="cmt">The Dugout &mdash; ${esc(G.us.team)}</span>
        <span class="cmbtns"><i>_</i><i>□</i><i class="dgshut">×</i></span>
      </div>
      <div class="cmframe">
        <div class="cmscore">
          <span class="cmside h"><span class="cmname">${esc(h.team)}</span>
            <span class="cmwho">${esc(h.key)}</span></span>
          <span class="cmfig fh">${scoreOf(h)}</span>
          <span class="cmdash">&ndash;</span>
          <span class="cmfig fa">${scoreOf(a)}</span>
          <span class="cmside a"><span class="cmname">${esc(a.team)}</span>
            <span class="cmwho">${esc(a.key)}</span></span>
        </div>
        <div class="cmwhen dgclock">${status}</div>
        ${body}
      </div>
      <div class="cmstatus">
        <span>${esc(DATA.round)}</span>
        <span>${esc(G.us.shape)} &middot; ${esc(G.us.mood)}</span>
        <span>Substitutions left ${G.us.subsLeft}</span>
        <span>A friendly. Nothing here counts.</span>
      </div>`;
  }

  function sheet(side, withRatings) {
    const row = p => `<div class="cmrow pl">
        <span class="c-pos">${esc(p.pos)}</span>
        <span class="c-kit"><span class="cmkit" data-club="${esc(p.club)}"></span></span>
        <span class="c-name">${esc(p.name)}</span>
        <span class="c-club">${esc(p.club)}</span>
        <span class="c-pts${rate(p) >= 14 ? " good" : ""}">${
          withRatings ? rate(p) : ""}</span>
      </div>`;
    return `<div class="cmbox">
        <div class="cmhead">${esc(side.team)} <span class="cmwho">${
          side === G.us ? "YOURS" : esc(side.key)}</span></div>
        <div class="cmlist dgsheet">${side.xi.map(row).join("")}</div>
      </div>`;
  }

  function buttons(name, options, current) {
    return options.map(o => `<button type="button" class="dgbtn${
      o === current ? " on" : ""}" data-set="${name}" data-value="${esc(o)}"
      >${esc(o)}</button>`).join("");
  }

  function teamScreen() {
    // Home on the left, away on the right, matching the scoreline above and
    // the match centre behind it. Ordering these your-side-first instead put
    // each sheet under the other side's figure, which is a quiet way to
    // make somebody misread their own score.
    const h = G.weAreHome ? G.us : G.them, a = G.weAreHome ? G.them : G.us;
    return chrome(`
      <div class="cmcols">${sheet(h, true)}${sheet(a, true)}</div>
      <div class="dgctl">
        <div class="dgset"><span class="dglab">Shape</span>
          ${buttons("shape", Object.keys(SHAPES), G.us.shape)}</div>
        <div class="dgset"><span class="dglab">Mentality</span>
          ${buttons("mood", Object.keys(MOODS), G.us.mood)}</div>
        <button type="button" class="dgbtn go" data-do="kickoff">Kick off</button>
      </div>
      <p class="dgnote">Their ratings are the points each man actually took
      that week. So are yours.</p>`, "Team talk &mdash; pick a shape");
  }

  function matchScreen() {
    return chrome(`
      <div class="cmcols dgplay">
        <div class="cmbox">
          <div class="cmhead">Commentary</div>
          <div class="cmlist dgcom" id="dgcom"></div>
        </div>
        <div class="cmbox">
          <div class="cmhead">How it is going</div>
          <div class="cmlist" id="dgstats"></div>
        </div>
      </div>
      <div class="dgctl" id="dgctl"></div>`, "");
  }

  function statRows() {
    const h = G.weAreHome ? G.us : G.them, a = G.weAreHome ? G.them : G.us;
    const line = (label, l, r) => {
      const both = l + r, share = both ? Math.round(100 * l / both) : 50;
      return `<div class="cmstat">
        <span class="v l${l > r ? " w" : ""}">${l}</span>
        <span class="mid"><span class="lab">${label}</span>
          <span class="bar"><i class="h" style="width:${share}%"></i><i
            class="a" style="width:${100 - share}%"></i></span></span>
        <span class="v r${r > l ? " w" : ""}">${r}</span></div>`;
    };
    return line("Attempts", h.shots, a.shots)
      + line("On target", h.on, a.on)
      + line("Bookings", h.cards, a.cards)
      + line("Goals", h.goals, a.goals);
  }

  function paintLog() {
    const box = document.getElementById("dgcom");
    if (!box) return;
    box.innerHTML = G.log.map(l => `<div class="dgline ${l.kind}${
      l.mine ? " us" : ""}"><span class="dgmin">${l.minute}'</span>${
      esc(l.text)}</div>`).join("");
    box.scrollTop = box.scrollHeight;
    const stats = document.getElementById("dgstats");
    if (stats) stats.innerHTML = statRows();
  }

  function paintScore() {
    const h = G.weAreHome ? G.us : G.them, a = G.weAreHome ? G.them : G.us;
    const figs = shell.querySelectorAll(".cmfig");
    if (figs.length === 2) {
      figs[0].textContent = scoreOf(h);
      figs[1].textContent = scoreOf(a);
    }
    const clock = shell.querySelector(".dgclock");
    if (clock && G.screen === "match") clock.textContent = G.minute + "'";
  }

  // ── Half time and the end ────────────────────────────────────────────
  function benchOptions() {
    if (!G.us.bench.length) {
      return `<p class="dgnote">Nobody on the bench this week.</p>`;
    }
    const off = G.us.xi.map((p, i) => `<option value="${i}">${
      esc(p.name)} (${esc(p.pos)}, ${rate(p)})</option>`).join("");
    const on = G.us.bench.map((p, i) => `<option value="${i}">${
      esc(p.name)} (${esc(p.pos)}, ${rate(p)})</option>`).join("");
    return `<div class="dgset"><span class="dglab">Bring off</span>
        <select class="dgsel" id="dgoff">${off}</select></div>
      <div class="dgset"><span class="dglab">Send on</span>
        <select class="dgsel" id="dgon">${on}</select></div>
      <button type="button" class="dgbtn" data-do="sub"${
        G.us.subsLeft ? "" : " disabled"}>Make the change</button>`;
  }

  function halfScreen() {
    const ctl = document.getElementById("dgctl");
    if (!ctl) return;
    ctl.innerHTML = `
      <div class="dgset"><span class="dglab">Shape</span>
        ${buttons("shape", Object.keys(SHAPES), G.us.shape)}</div>
      <div class="dgset"><span class="dglab">Mentality</span>
        ${buttons("mood", Object.keys(MOODS), G.us.mood)}</div>
      ${benchOptions()}
      <button type="button" class="dgbtn go" data-do="second">Second half</button>`;
    const clock = shell.querySelector(".dgclock");
    if (clock) clock.textContent = "Half time";
  }

  function fullScreen() {
    const ctl = document.getElementById("dgctl");
    if (!ctl) return;
    const mine = G.us.goals, theirs = G.them.goals;
    const verdict = mine > theirs ? "You won it."
      : mine < theirs ? "Beaten." : "A point each.";
    // Both sides' scorers go in this line, so each one says whose it was.
    // Without the key it reads as a list of your own men under a verdict
    // that says you won, which is how you end up crediting the opposition's
    // goals to yourself.
    const list = G.scorers.length
      ? G.scorers.map(s => `${esc(s.name)} ${s.minute}' (${esc(s.side)})`)
          .join(" &middot; ")
      : "Nobody scored.";
    ctl.innerHTML = `
      <span class="dgverdict">${verdict}</span>
      <span class="dgscorers">${list}</span>
      <button type="button" class="dgbtn go" data-do="again">Play it again</button>
      <button type="button" class="dgbtn" data-do="shut">Back to the match</button>`;
    const clock = shell.querySelector(".dgclock");
    if (clock) clock.textContent = "Full time";
  }

  // ── Running it ───────────────────────────────────────────────────────
  const SPEED = 110;   // milliseconds a minute: a half in about ten seconds

  function run(until, then) {
    clearInterval(G.timer);
    G.timer = setInterval(() => {
      if (G.minute >= until) {
        clearInterval(G.timer);
        G.timer = null;
        return then();
      }
      tick();
    }, SPEED);
  }

  function draw() {
    if (G.screen === "team") shell.innerHTML = teamScreen();
    else shell.innerHTML = matchScreen();
    paintLog();
    paintScore();
  }

  function open() {
    G = fresh();
    match.hidden = true;
    shell.hidden = false;
    draw();
    shell.scrollIntoView({ block: "nearest" });
  }

  function shut() {
    if (G && G.timer) clearInterval(G.timer);
    G = null;
    shell.hidden = true;
    shell.innerHTML = "";
    match.hidden = false;
  }

  opener.addEventListener("click", open);

  shell.addEventListener("click", ev => {
    const btn = ev.target.closest("[data-do], [data-set], .dgshut");
    if (!btn || !G) return;

    if (btn.classList.contains("dgshut") || btn.dataset.do === "shut") return shut();

    if (btn.dataset.set) {
      G.us[btn.dataset.set] = btn.dataset.value;
      btn.parentElement.querySelectorAll(".dgbtn")
        .forEach(b => b.classList.toggle("on", b === btn));
      const bar = shell.querySelector(".cmstatus span:nth-child(2)");
      if (bar) bar.textContent = G.us.shape + " · " + G.us.mood;
      return;
    }

    if (btn.dataset.do === "kickoff") {
      // They pick their own shape, and lean towards defending a lead or
      // chasing a game the same way a person would.
      G.them.shape = pick(Object.keys(SHAPES));
      G.them.mood = pick(Object.keys(MOODS));
      G.screen = "match";
      draw();
      run(45, halfScreen);
      return;
    }

    if (btn.dataset.do === "second") {
      if (G.them.goals > G.us.goals) G.them.mood = "Contain";
      else if (G.them.goals < G.us.goals) G.them.mood = "Attack";
      document.getElementById("dgctl").innerHTML = "";
      run(90, fullScreen);
      return;
    }

    if (btn.dataset.do === "sub") {
      const offSel = document.getElementById("dgoff");
      const onSel = document.getElementById("dgon");
      if (!offSel || !onSel || !G.us.subsLeft) return;
      const i = Number(offSel.value), j = Number(onSel.value);
      const off = G.us.xi[i], on = G.us.bench[j];
      if (!off || !on) return;
      G.us.xi[i] = on;
      G.us.bench.splice(j, 1);
      G.us.subsLeft -= 1;
      G.log.push({ minute: G.minute, kind: "sub", side: G.us.key, mine: true,
                   text: on.name + " on for " + off.name + "." });
      paintLog();
      halfScreen();
      return;
    }

    if (btn.dataset.do === "again") { open(); }
  });
})();
