/**
 * The one who leaves it to the last minute.
 *
 * Nobody tests at two minutes to the deadline, because testing happens in a
 * quiet moment and this is the opposite of one. It is also when half the
 * league actually picks a team.
 *
 * The question that matters is the last one: the page was loaded while the
 * round was open, the deadline goes by while they are still fiddling with
 * the bench, and then they press Save. A refusal the manager cannot see is
 * worse than no refusal at all — they walk away believing the team is in.
 */
export default {
  id: "deadline-rush",
  name: "The one who leaves it to the last minute",
  brief: "You have just remembered. The deadline is two minutes away. Get " +
         "your team in — then find out what happens if you are thirty " +
         "seconds too slow.",
  minutes: 2,

  async run(ctx) {
    const { page } = ctx;
    const me = await ctx.signIn("RM");
    ctx.note(`the round in play is GW${ctx.stage.gameweek}, ` +
             `${ctx.stage.seconds_left}s left when the sandbox was built`);

    // ── Arriving ───────────────────────────────────────────────────────────
    await page.goto(ctx.stage.base_url, { waitUntil: "load" });
    await ctx.shot("landing");

    // Does anything on the first screen say the clock is running? On a phone
    // the first screen is the only part of a page that reliably gets read.
    // Visible text and the whole document, separately: this app folds its
    // explainers away behind info icons, and wording a manager cannot see
    // is not wording they have been given.
    const seen = (await page.locator("body").innerText()).toLowerCase();
    const whole = (await page.locator("body")
      .evaluate(el => el.textContent)).toLowerCase();
    const says = t => /deadline|closes in|time left|\bto go\b/.test(t);
    const mentions = says(seen);
    ctx.note(`the landing page ${mentions ? "mentions" : "never mentions"} ` +
             `a deadline in what is on screen` +
             (!mentions && says(whole) ? ", though it does in folded-away text"
               : ""));

    const clock = page.locator("[data-deadline]:visible, #countdown:visible").first();
    if (await clock.count()) {
      const where = await ctx.aboveFold(clock);
      const says = (await clock.innerText().catch(() => "")).trim();
      ctx.note(`the landing page clock reads ${JSON.stringify(says)}` +
               (where ? ` at y=${where.y} of ${where.fold}` : ""));
      if (where && !where.visible) {
        ctx.friction("the countdown is below the fold on the landing page",
          `It sits at y=${where.y} on a ${where.fold}pt screen, so a manager ` +
          `arriving with two minutes left has to scroll to find out.`);
      }
    } else {
      ctx.friction("the landing page never says the deadline is close",
        `No countdown on the first page a signed-in manager sees, and ` +
        (mentions ? "the deadline is named but never counted down"
          : says(whole) ? "the only mention of a deadline is folded away "
            + "behind an info icon" : "no mention of a deadline at all") +
        `. With two minutes left the page leads on last round's score and a ` +
        `pitch of last round's team. The one thing that is urgent is the one ` +
        `thing missing.`);
    }

    // ── Getting to the team sheet ──────────────────────────────────────────
    // Visible only: the same links exist inside a menu that is closed, and a
    // link a manager cannot see is not a route they can take.
    const direct = page.locator('a[href^="/declare"]:visible').first();
    if (await direct.count()) {
      await ctx.tap(direct, "a link to the team sheet from the landing page");
    } else {
      // The rail shortens every label on a phone and the crest menu is a
      // button, so a manager may have to open a menu first. Count that.
      const crest = page.locator("#crestbtn");
      if (await crest.count()) {
        await ctx.tap(crest, "the crest menu, because nothing else linked to it");
        const inMenu = page.locator('#crestnav a[href^="/declare"]').first();
        if (await inMenu.count()) {
          await ctx.tap(inMenu, "the team sheet, from inside the menu");
          ctx.friction("the team sheet is two taps away behind a menu",
            "With the deadline minutes off, picking a team is the only thing " +
            "a manager came to do, and no link to it is on the first screen.");
        }
      }
      if (!page.url().includes("/declare")) {
        ctx.friction("no route to the team sheet was found by tapping",
          "Had to navigate to /declare by address. A manager cannot.");
        await page.goto(`${ctx.stage.base_url}/declare`, { waitUntil: "load" });
      }
    }
    await page.waitForLoadState("load");
    await ctx.shot("the-team-sheet");

    // ── Is the clock on the page you actually need it on? ──────────────────
    const picker = page.locator("#countdown");
    if (await picker.count()) {
      const says = (await picker.innerText()).trim();
      const where = await ctx.aboveFold(picker);
      ctx.note(`the picker's countdown reads ${JSON.stringify(says)}` +
               (where ? ` at y=${where.y}` : ""));
      if (!/\d/.test(says)) {
        ctx.friction("the countdown shows no number",
          `It reads ${JSON.stringify(says)} with two minutes left, so it does ` +
          `not tell a manager how long they have.`);
      }
    } else {
      ctx.broken("no countdown on the team sheet",
        "The page you pick a team on never says when the deadline is.");
    }

    const save = page.locator("#save");
    if (await save.isDisabled()) {
      ctx.broken("Save is disabled while the round is still open",
        `${ctx.stage.seconds_left}s were left when the sandbox was built and ` +
        `the deadline had not passed, but the button cannot be pressed.`);
      return;
    }

    // ── Make a change, the way a hurried manager does ──────────────────────
    const before = await eleven(page);
    const swapped = await swap(ctx);
    if (!swapped) {
      ctx.note("no legal swap was available on the pitch, so the save below " +
               "is of an unchanged team — which still proves the save path");
    } else {
      const after = await eleven(page);
      if (same(before, after)) {
        ctx.broken("a swap on the pitch changed nothing",
          "Two taps that the page lit up as a legal swap left the same " +
          "eleven on the pitch.");
      }
      // Having changed the team, is the manager told anywhere they can see
      // that it is not saved? Anywhere counts — the status line, a bar, a
      // note — but it has to be on the screen, not in the markup.
      const said = (await page.locator("#status").innerText()).trim();
      const bar = page.locator("#unsaved:visible");
      const barSays = await bar.count()
        ? (await bar.innerText()).trim().replace(/\s+/g, " ") : "";
      ctx.note(`after the swap the status line says ${JSON.stringify(said)}` +
               ` and the unsaved bar says ${JSON.stringify(barSays)}`);
      if (!said && !barSays) {
        ctx.friction("a swap made by hand says nothing about saving",
          "Tapping two players on the pitch swaps them and says nothing " +
          "anywhere, while the Apply button beside a suggested change says " +
          "\"Swapped — press Save team\". A manager in a hurry can make the " +
          "change, see it on the pitch, and leave without saving it.");
      }
      // The substitutes are at the bottom of a phone screen and Save team is
      // at the top, so being told is only half of it: it has to be on screen
      // beside the change, and there has to be something to press.
      if (barSays) {
        const where = await ctx.aboveFold(bar);
        const canSave = await page.locator("#unsaved button:visible").count();
        ctx.note(`the bar sits at y=${where?.y} of ${where?.fold} and ` +
                 `${canSave ? "carries" : "does not carry"} a way to save`);
        if (where && !where.visible) {
          ctx.friction("the unsaved-changes bar is off screen",
            `It sits at y=${where.y} on a ${where.fold}pt screen, so the ` +
            `manager who needs it has to scroll to be warned.`);
        }
      }
    }
    await ctx.shot("after-the-swap");

    await ctx.tap(save, "Save team");
    await page.waitForFunction(
      () => !/^Saving/.test(document.getElementById("status")?.textContent ?? ""),
      null, { timeout: 10000 }).catch(() => {});
    const first = (await page.locator("#status").innerText()).trim();
    ctx.note(`after saving in time, the page says ${JSON.stringify(first)}`);
    if (!/saved/i.test(first)) {
      ctx.broken("a team saved before the deadline was not accepted",
        `With the round open, Save reported ${JSON.stringify(first)}.`);
    }
    await ctx.shot("saved-in-time");

    // ── Now be thirty seconds too slow ─────────────────────────────────────
    // Waited out in real time rather than by moving the deadline. Moving it
    // would leave the page's own clock counting to the old one, and the
    // stale countdown that produced would be mine, not the app's. Letting
    // the staged deadline arrive on its own is the thing that really
    // happens: the page stays open, untouched, and goes out of date.
    const due = new Date(ctx.stage.deadline).getTime() + 3000;
    const wait = due - Date.now();
    ctx.note(`waiting ${Math.max(0, Math.round(wait / 1000))}s for the ` +
             `deadline to pass with the team sheet still open`);
    if (wait > 0) await page.waitForTimeout(wait);
    // The countdown ticks every 30 seconds, so give it one.
    await page.waitForTimeout(31000);

    await swap(ctx);
    await ctx.tap(save, "Save team, after the deadline has gone");
    await page.waitForFunction(
      () => !/^Saving/.test(document.getElementById("status")?.textContent ?? ""),
      null, { timeout: 10000 }).catch(() => {});
    const late = (await page.locator("#status").innerText()).trim();
    ctx.note(`after the deadline, the page says ${JSON.stringify(late)}`);
    await ctx.shot("too-late");

    if (/saved/i.test(late)) {
      ctx.broken("a team was accepted after the deadline",
        `Save reported ${JSON.stringify(late)} with the deadline in the past. ` +
        `Either the round is not locked or the page is lying about it.`);
    } else if (!/deadline|passed|closed/i.test(late)) {
      ctx.friction("the refusal does not say the deadline is why",
        `It reads ${JSON.stringify(late)}, which leaves a manager to guess ` +
        `whether it was them, the network, or the round shutting.`);
    } else {
      ctx.note("the refusal is shown on screen and says the deadline is why");
    }

    // And what does the countdown claim now? A clock still showing time left
    // beside a refusal that says there is none is the worst of both.
    if (await picker.count()) {
      const stillSays = (await picker.innerText()).trim();
      ctx.note(`the countdown now reads ${JSON.stringify(stillSays)}`);
      if (/\d/.test(stillSays) && !/0+:0+/.test(stillSays)
          && !/gone|passed|closed/i.test(stillSays)) {
        ctx.friction("the countdown still shows time left after the deadline",
          `It reads ${JSON.stringify(stillSays)} while the save is being ` +
          `refused for the deadline having passed.`);
      }
    }
  },
};

/** Who is on the pitch right now, by name, straight off the page. */
async function eleven(page) {
  return page.$$eval("#rows button.player .pn", els =>
    els.map(e => e.textContent.trim()).sort());
}

const same = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

/** Swap a substitute in, the way the pitch expects: pick one, pick a partner.
 *  Clicks the shirt rather than the name — tapping a name opens that
 *  player's stats instead, which is its own finding if it trips a manager. */
async function swap(ctx) {
  const { page } = ctx;
  const bench = page.locator("#benchrow button.player").first();
  if (!(await bench.count())) return false;
  await ctx.tap(bench.locator(".shirt"), "a substitute");

  const target = page.locator("#rows button.player.target").first();
  if (!(await target.count())) {
    await page.keyboard.press("Escape").catch(() => {});
    return false;
  }
  await ctx.tap(target.locator(".shirt"), "the player to drop for him");
  const said = (await page.locator("#status").innerText()).trim();
  ctx.note(`the pitch says ${JSON.stringify(said)}`);
  return true;
}
