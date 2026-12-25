#!/usr/bin/env node
/**
 * Walk the app as a manager would, and write down what happened.
 *
 * Each persona gets its own sandbox: a fresh copy of the database and a
 * deadline staged where that persona needs it (see stage.py). Nothing here
 * touches the working database, and nothing it does survives the run.
 *
 * Two kinds of finding come out, and they are deliberately not mixed:
 *
 *   BROKEN    the app let something happen that the rules forbid, or refused
 *             something they allow. Verifiable. It belongs in test_app.py as
 *             an assertion, and then it gets fixed.
 *   FRICTION  the app worked, but getting there was harder than it should
 *             be. An opinion, from a poor proxy for a real manager. It goes
 *             on a list for a person to judge, and is never auto-fixed.
 *
 *     node playtest/play.mjs                 # every persona
 *     node playtest/play.mjs deadline-rush   # one of them
 */
import { spawn, spawnSync } from "node:child_process";
import { mkdirSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

// Resolved the CommonJS way on purpose: it finds a Playwright installed
// globally as well as one in node_modules, where a bare ESM import only
// finds the latter.
const { chromium, devices } = createRequire(import.meta.url)("playwright");

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = dirname(HERE);
const OUT = join(HERE, "out");
const PHONE = devices["iPhone 14 Pro"] ?? { viewport: { width: 393, height: 852 } };

const PERSONAS = ["deadline-rush", "undo-mistake"];

// ── The sandbox ────────────────────────────────────────────────────────────
function prepare(dir, minutes, port) {
  rmSync(dir, { recursive: true, force: true });
  const r = spawnSync("python3", [join(HERE, "stage.py"), "--prepare",
    "--minutes", String(minutes), "--dir", dir, "--port", String(port)],
    { cwd: ROOT, encoding: "utf8" });
  if (r.status !== 0) throw new Error(`stage failed:\n${r.stderr || r.stdout}`);
  return JSON.parse(readFileSync(join(dir, "stage.json"), "utf8"));
}

async function serve(stage) {
  const proc = spawn("python3", ["-m", "uvicorn", "app.main:app",
    "--host", "127.0.0.1", "--port", String(stage.port), "--log-level", "warning"],
    { cwd: join(ROOT, "season-app"), env: { ...process.env, ...stage.env },
      stdio: ["ignore", "pipe", "pipe"] });
  let log = "";
  proc.stdout.on("data", d => { log += d; });
  proc.stderr.on("data", d => { log += d; });

  const until = Date.now() + 30000;
  while (Date.now() < until) {
    if (proc.exitCode !== null) throw new Error(`app exited:\n${log}`);
    try {
      const res = await fetch(`${stage.base_url}/healthz`).catch(() =>
        fetch(stage.base_url));
      if (res) return { proc, log: () => log };
    } catch { /* not up yet */ }
    await new Promise(r => setTimeout(r, 250));
  }
  proc.kill("SIGKILL");
  throw new Error(`app never answered:\n${log}`);
}

// ── What a persona is given ────────────────────────────────────────────────
function makeContext(page, stage, dir, shots) {
  const journal = [], findings = [];
  let taps = 0, step = 0;

  const ctx = {
    page, stage,
    managers: stage.managers,
    manager: key => stage.managers.find(m => m.key === key),

    note(text) { journal.push({ kind: "note", text }); },

    /** A finding the rules decide: the app allowed or refused something. */
    broken(summary, detail) {
      findings.push({ kind: "broken", summary, detail, step });
      journal.push({ kind: "broken", text: summary });
    },

    /** A finding a person decides: it worked, but it was hard. */
    friction(summary, detail) {
      findings.push({ kind: "friction", summary, detail, step });
      journal.push({ kind: "friction", text: summary });
    },

    async shot(label) {
      step += 1;
      const name = `${String(step).padStart(2, "0")}-${label.replace(/\W+/g, "-")}.png`;
      await page.screenshot({ path: join(shots, name) });
      journal.push({ kind: "shot", text: label, file: name });
      return name;
    },

    /** Sign this browser in as a manager, the way their own link does. */
    async signIn(key) {
      const m = ctx.manager(key);
      if (!m) throw new Error(`no manager ${key}`);
      await page.goto(`${stage.base_url}/m/${m.token}`, { waitUntil: "load" });
      journal.push({ kind: "note", text: `signed in as ${key} (${m.team})` });
      return m;
    },

    /** A second manager, in their own browser. Sessions are cookies, so this
     *  needs its own context — two pages of one context are one manager. */
    async openAs(key) {
      const m = ctx.manager(key);
      if (!m) throw new Error(`no manager ${key}`);
      const other = await page.context().browser().newContext({ ...PHONE });
      const p = await other.newPage();
      await p.goto(`${stage.base_url}/m/${m.token}`, { waitUntil: "load" });
      journal.push({ kind: "note", text: `${key} (${m.team}) opened the app too` });
      return { page: p, manager: m, close: () => other.close() };
    },

    /** Tap something, counting it. Taps are the currency of a phone. */
    async tap(locator, what) {
      taps += 1;
      await locator.click({ timeout: 5000 });
      journal.push({ kind: "tap", text: what ?? "tapped" });
    },

    taps: () => taps,

    /** Whether a thing is on screen without scrolling, which on a phone is
     *  the only part of a page that reliably gets read. */
    async aboveFold(locator) {
      const box = await locator.boundingBox().catch(() => null);
      if (!box) return null;
      const h = page.viewportSize().height;
      return { y: Math.round(box.y), fold: h, visible: box.y + box.height <= h };
    },

    journal, findings,
  };
  return ctx;
}

// ── The report ─────────────────────────────────────────────────────────────
function report(runs) {
  const lines = ["# Playtest", "",
    `Run ${new Date().toISOString().replace("T", " ").slice(0, 16)} UTC, ` +
    `on a throwaway copy of the league.`, ""];

  const all = runs.flatMap(r => r.findings.map(f => ({ ...f, persona: r.name })));
  const broken = all.filter(f => f.kind === "broken");
  const friction = all.filter(f => f.kind === "friction");

  lines.push("## What the rules say is wrong", "");
  if (!broken.length) {
    lines.push("Nothing. Every rule these personas tried to break held.", "");
  } else {
    lines.push("Each of these is checkable. It belongs in `season-app/test_app.py`",
      "as an assertion before it is fixed.", "");
    for (const f of broken) {
      lines.push(`- **${f.summary}** — ${f.persona}`, `  ${f.detail}`, "");
    }
  }

  lines.push("## What was harder than it should be", "");
  if (!friction.length) {
    lines.push("Nothing worth reporting.", "");
  } else {
    lines.push("Opinions, from a poor proxy for a real manager. Judge them;",
      "do not let anything fix them on your say-so alone.", "");
    for (const f of friction) {
      lines.push(`- **${f.summary}** — ${f.persona}`, `  ${f.detail}`, "");
    }
  }

  for (const run of runs) {
    lines.push(`## ${run.name}`, "", `> ${run.brief}`, "",
      `${run.taps} taps. ${run.findings.length} findings. ` +
      `Deadline staged ${run.minutes} minutes out.`, "");
    if (run.error) lines.push("", `**The run stopped:** \`${run.error}\``, "");
    for (const e of run.journal) {
      if (e.kind === "shot") lines.push(`![${e.text}](shots/${run.id}/${e.file})`, "");
      else if (e.kind === "tap") lines.push(`- tap: ${e.text}`);
      else if (e.kind === "broken") lines.push(`- **BROKEN:** ${e.text}`);
      else if (e.kind === "friction") lines.push(`- **FRICTION:** ${e.text}`);
      else lines.push(`- ${e.text}`);
    }
    lines.push("");
  }
  return lines.join("\n");
}

// ── Running them ───────────────────────────────────────────────────────────
async function main() {
  const wanted = process.argv.slice(2);
  const names = wanted.length ? wanted : PERSONAS;
  mkdirSync(OUT, { recursive: true });

  const browser = await chromium.launch();
  const runs = [];
  let port = 8137;

  for (const id of names) {
    const persona = (await import(`./personas/${id}.mjs`)).default;
    const dir = join(OUT, `sandbox-${id}`);
    const shots = join(OUT, "shots", id);
    mkdirSync(shots, { recursive: true });

    const stage = prepare(dir, persona.minutes, port++);
    const server = await serve(stage);
    const page = await browser.newPage({ ...PHONE });
    const ctx = makeContext(page, stage, dir, shots);

    // A page that throws may still look fine in a screenshot: the handler
    // that did not run leaves no mark. Worth hearing about either way.
    page.on("pageerror", e => ctx.broken("the page threw a JavaScript error",
      `${e.message}. Whatever that handler was going to do did not happen.`));
    page.on("console", m => {
      if (m.type() === "error") ctx.note(`console error: ${m.text()}`);
    });

    let error = null;
    try {
      await persona.run(ctx);
    } catch (e) {
      error = e.message;
    }
    await page.close();
    server.proc.kill("SIGTERM");
    rmSync(dir, { recursive: true, force: true });

    runs.push({ id, name: persona.name, brief: persona.brief,
      minutes: persona.minutes, taps: ctx.taps(),
      journal: ctx.journal, findings: ctx.findings, error });

    const b = ctx.findings.filter(f => f.kind === "broken").length;
    const f = ctx.findings.filter(f => f.kind === "friction").length;
    console.log(`${persona.name}: ${ctx.taps()} taps, ${b} broken, ${f} friction` +
      (error ? ` — STOPPED: ${error}` : ""));
  }

  await browser.close();
  const md = report(runs);
  writeFileSync(join(OUT, "report.md"), md);
  console.log(`\nwrote ${join(OUT, "report.md")}`);
}

main().catch(e => { console.error(e); process.exit(1); });
