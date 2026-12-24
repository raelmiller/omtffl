/**
 * The one who makes a mistake and tries to undo it.
 *
 * The least-tested manager in any league, and the one the rules were written
 * for. From the rulebook, on free agency:
 *
 *   "A player DROPPED once the run has finished is frozen for the rest of
 *    that gameweek: nobody ELSE may pick him up until the next round, though
 *    whoever let him go may take him back — that costs a move and gains them
 *    nothing they did not already have, and it means a drop made in error is
 *    recoverable rather than costing a week."
 *
 * So the engine has a rule built for this exact moment. Three things are
 * worth knowing and only one of them is about the engine: that taking him
 * back works, that nobody else can get him in the meantime, and whether the
 * interface says so at the moment a manager needs to hear it.
 */
export default {
  id: "undo-mistake",
  name: "The one who drops the wrong player",
  brief: "You meant to drop your reserve keeper. You dropped a defender who " +
         "starts every week. Get him back — and find out whether anyone else " +
         "can take him first.",
  // Six hours out: free agency only opens once the waiver run has happened,
  // which is a fixed number of hours before the deadline (24 by default).
  minutes: 360,

  async run(ctx) {
    const { page } = ctx;
    await ctx.signIn("RM");
    ctx.note(`GW${ctx.stage.gameweek}, phase ${ctx.stage.phase}` +
             `, free agency ${ctx.stage.free_agency ? "open" : "shut"}`);
    if (!ctx.stage.free_agency) {
      ctx.broken("free agency was not open six hours before the deadline",
        `The waiver run is meant to happen a fixed number of hours before ` +
        `the deadline and open the pool after it. Phase was ` +
        `${JSON.stringify(ctx.stage.phase)}.`);
      return;
    }

    // ── Finding the pool ───────────────────────────────────────────────────
    await page.goto(ctx.stage.base_url, { waitUntil: "load" });
    await ctx.shot("landing");
    const link = page.locator('a[href^="/waivers"]:visible').first();
    if (await link.count()) {
      await ctx.tap(link, "a link to this week's moves");
    } else {
      const crest = page.locator("#crestbtn");
      if (await crest.count()) await ctx.tap(crest, "the crest menu");
      const inMenu = page.locator('#crestnav a[href^="/waivers"]').first();
      if (await inMenu.count()) await ctx.tap(inMenu, "free agents, from the menu");
      else {
        ctx.friction("no route to the free-agent pool was found by tapping",
          "Had to navigate to /waivers by address. A manager cannot.");
        await page.goto(`${ctx.stage.base_url}/waivers`, { waitUntil: "load" });
      }
    }
    await page.waitForLoadState("load");
    await ctx.shot("the-pool");

    // ── The mistake ────────────────────────────────────────────────────────
    // Read the page's own data rather than its table, because that is what
    // the page itself acts on — anything else would be testing my scraping.
    const pick = await page.evaluate(() => {
      const squad = JSON.parse(document.getElementById("squad-data").textContent);
      const free = JSON.parse(document.getElementById("free-data").textContent);
      for (const mine of squad) {
        const match = free.find(f => f.position === mine.position && !f.mine);
        if (match) return { drop: mine, add: match };
      }
      return null;
    }).catch(() => null);

    if (!pick) {
      ctx.note("no same-position free agent was available to swap for, so " +
               "this persona has nothing to get wrong this week");
      return;
    }
    ctx.note(`about to drop ${pick.drop.name} (${pick.drop.position}) ` +
             `for ${pick.add.name}`);

    const took = await take(ctx, pick.drop, pick.add);
    if (!took.ok) {
      ctx.broken("a legal free-agent move was refused",
        `Dropping ${pick.drop.name} for ${pick.add.name}, both ` +
        `${pick.drop.position}, inside free agency: ${JSON.stringify(took.said)}`);
      return;
    }
    await ctx.shot("the-mistake");
    ctx.note(`${pick.drop.name} is gone. This is the moment a manager realises.`);

    // ── Does anything on screen say it can be undone? ───────────────────────
    // Read twice. Explainers on this app fold away behind an info icon, and
    // text inside one is in the document but not on the screen: counting it
    // as said would be a kindness the manager never receives, and counting
    // it as missing would be a finding that is simply wrong.
    const seen = (await page.locator("body").innerText()).toLowerCase();
    const whole = (await page.locator("body")
      .evaluate(el => el.textContent)).toLowerCase();
    // Deliberately narrow. "Take him now" is the button that makes the move
    // in the first place, so anything matching a bare "take him" would find
    // reassurance in the very control that caused the mistake.
    const reassures = t =>
      /take (him |them |someone |anyone )?back|get (him |them )?back/.test(t)
      || /you let go|let go yourself|still take them|back in the pool/.test(t);

    const onScreen = reassures(seen);
    const inDocument = reassures(whole);
    const namesHim = seen.includes(pick.drop.name.toLowerCase());
    ctx.note(`after the drop the page ${namesHim ? "still names" : "never names"} ` +
             `${pick.drop.name}; reassurance that he can be taken back is ` +
             `${onScreen ? "on screen" : inDocument ? "in the page but folded away"
               : "nowhere in the page"}`);

    if (!inDocument) {
      ctx.friction("nothing tells a manager a dropped player can be taken back",
        `The rules say whoever let a player go may take him back for the rest ` +
        `of the gameweek, and the engine honours it, but after dropping ` +
        `${pick.drop.name} the page does not say so anywhere.`);
    } else if (!onScreen) {
      ctx.friction("the reassurance is folded away behind an info icon",
        `The page does say a manager can take back someone they let go — in ` +
        `collapsed explainers, written for someone reading the rules before ` +
        `they need them. At the moment the mistake is made, the screen shows ` +
        `"${pick.add.name} for ${pick.drop.name}" with a tick and moves on; ` +
        `${pick.drop.name} is not named again and the "out of reach this week" ` +
        `list deliberately excludes him, so the one manager who needs to know ` +
        `sees nothing.`);
    }

    // ── Can anyone else get him? The freeze says no. ────────────────────────
    const rival = ctx.managers.find(m => m.key !== "RM");
    const other = await ctx.openAs(rival.key);
    try {
      await other.page.goto(`${ctx.stage.base_url}/waivers`, { waitUntil: "load" });
      const theirs = await other.page.evaluate((droppedId) => {
        const squad = JSON.parse(document.getElementById("squad-data").textContent);
        const free = JSON.parse(document.getElementById("free-data").textContent);
        return {
          offered: free.some(f => f.id === droppedId),
          mate: squad.find(p => p.position === "DEF") || squad[0] || null,
        };
      }, pick.drop.id);

      if (theirs.offered) {
        ctx.broken("a dropped player is offered to another manager the same week",
          `${rival.key} was shown ${pick.drop.name} in their free-agent pool ` +
          `in the same gameweek RM dropped him. The freeze is meant to keep ` +
          `him out of everyone else's pool until the next round.`);
      } else {
        ctx.note(`${rival.key} is not offered ${pick.drop.name} — the freeze holds`);
      }

      // Offered or not, the refusal has to come from the server: a pool that
      // merely hides him is a pool anyone can post around.
      if (theirs.mate) {
        const res = await other.page.evaluate(async ([gw, drop, add]) => {
          const r = await fetch(`/waivers/${gw}/take`, {
            method: "POST",
            body: new URLSearchParams({ drop: String(drop), add: String(add) }),
          });
          return { status: r.status, body: await r.json() };
        }, [ctx.stage.gameweek, theirs.mate.id, pick.drop.id]);
        ctx.note(`${rival.key} posting for ${pick.drop.name} directly: ` +
                 `${res.status} ${JSON.stringify(res.body.errors ?? res.body)}`);
        if (res.body.ok) {
          ctx.broken("another manager can take a dropped player by posting",
            `${rival.key} successfully took ${pick.drop.name} in the same ` +
            `gameweek RM dropped him, by posting to the endpoint. Hiding him ` +
            `from the pool is not the same as refusing him.`);
        }
      }
    } finally {
      await other.close();
    }

    // ── Getting him back ───────────────────────────────────────────────────
    await page.reload({ waitUntil: "load" });
    const back = await take(ctx, pick.add, pick.drop);
    await ctx.shot("after-taking-him-back");
    if (!back.ok) {
      ctx.broken("a manager cannot take back a player they dropped by mistake",
        `Dropping ${pick.add.name} to re-add ${pick.drop.name} in the same ` +
        `gameweek was refused: ${JSON.stringify(back.said)}. The rulebook ` +
        `says this is exactly what the freeze is meant to allow.`);
    } else {
      const squad = await page.evaluate(() =>
        JSON.parse(document.getElementById("squad-data").textContent)
          .map(p => p.id));
      if (!squad.includes(pick.drop.id)) {
        ctx.broken("taking a dropped player back reported success but did not happen",
          `${pick.drop.name} is still not in the squad after the move was accepted.`);
      } else {
        ctx.note(`${pick.drop.name} is back. The mistake cost one move and ` +
                 `nothing else, which is what the rule promises.`);
      }
    }
  },
};

/** Drop one, add one, through the page's own controls. */
async function take(ctx, drop, add) {
  const { page } = ctx;
  const mine = page.locator(`#mine button.player, #mine button.pick`)
    .filter({ hasText: drop.name }).first();
  if (await mine.count()) {
    await ctx.tap(mine, `${drop.name}, to drop`);
  } else {
    ctx.friction(`could not find ${drop.name} in the drop list by name`,
      "The list of your own players did not offer him as something to tap.");
    return { ok: false, said: "no drop control" };
  }

  // The row is the target, not the name inside it: tapping a name opens that
  // player's stats instead. Aim at the position cell.
  const row = page.locator("#poolbody tr").filter({ hasText: add.name }).first();
  if (!(await row.count())) {
    // He may be past the first page of the pool.
    const more = page.locator("#showmore");
    for (let i = 0; i < 12 && await more.isVisible().catch(() => false); i++) {
      await ctx.tap(more, "show more free agents");
      if (await page.locator("#poolbody tr").filter({ hasText: add.name })
        .first().count()) break;
    }
  }
  const again = page.locator("#poolbody tr").filter({ hasText: add.name }).first();
  if (!(await again.count())) return { ok: false, said: "not in the pool on screen" };
  await ctx.tap(again.locator("td.cpos"), `${add.name}, to add`);

  // A move that lands reloads the page; one that is refused writes into the
  // status line and stays put. Watch for whichever comes, then settle the
  // question against a page fetched fresh, so the answer never depends on
  // having read the old DOM at the right moment.
  const reloaded = page.waitForEvent("load", { timeout: 10000 })
    .then(() => true).catch(() => false);
  await ctx.tap(page.locator("#takenow"), "Take him now");
  const navigated = await reloaded;
  let said = "";
  if (!navigated) {
    said = (await page.locator("#cstatus").innerText().catch(() => "")).trim();
  }

  await page.goto(`${ctx.stage.base_url}/waivers`, { waitUntil: "load" });
  const squad = await page.evaluate(() => {
    const el = document.getElementById("squad-data");
    return el ? JSON.parse(el.textContent).map(p => p.id) : [];
  }).catch(() => []);
  return {
    ok: squad.includes(add.id),
    said: said || (navigated ? "(the page reloaded)" : "(nothing said)"),
  };
}
