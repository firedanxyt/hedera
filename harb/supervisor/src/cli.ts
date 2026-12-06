// harb-supervisor commands:
//   run          watch harb (and run it, if HARB_CMD is set) and handle failures
//   topic:create make the public HCS topic for the log and ledger, prints its ID
//   review-now   one review of the log so far, printed, nothing executed
//   allowance    show the router's remaining allowance on USDC and WHBAR
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { AccountId, Client } from "@hiero-ledger/sdk";
import { HarbProcess, readAllowance, reapprove } from "./actions.js";
import { loadConfig, type Config } from "./config.js";
import { parseLine, tsec } from "./events.js";
import { ConsoleLog, createTopic, HcsLog, type Log } from "./hcs.js";
import { loadKey } from "./key.js";
import type { LlmConfig } from "./llm.js";
import { Mirror } from "./mirror.js";
import { createPaidFetch, type Payment } from "./payments.js";
import { Supervisor } from "./supervisor.js";
import { resolveNewest, Tail } from "./tail.js";

function client(cfg: Config) {
  const key = loadKey(cfg.keyFile);
  const c = cfg.network === "mainnet" ? Client.forMainnet() : Client.forTestnet();
  c.setOperator(AccountId.fromString(cfg.account), key);
  return { c, key };
}

function llmFor(cfg: Config, key: ReturnType<typeof loadKey>, payments: Payment[]): LlmConfig | undefined {
  if (!cfg.llm.baseUrl || !cfg.llm.model) return undefined;
  const fetchFn = cfg.llm.payWithX402
    ? createPaidFetch(
        { accountId: cfg.account, key, network: cfg.network, maxUsdPerPayment: cfg.x402.maxUsdPerPayment, maxTinybarPerPayment: cfg.x402.maxTinybarPerPayment, prefer: cfg.x402.prefer },
        (p) => payments.push(p),
      )
    : undefined;
  return { baseUrl: cfg.llm.baseUrl, model: cfg.llm.model, apiKey: cfg.llm.apiKey, fetchFn, timeoutMs: cfg.llm.timeoutMs };
}

function unitActive(unit: string) {
  try {
    return execFileSync("systemctl", ["is-active", unit], { encoding: "utf8", timeout: 5000 }).trim() === "active";
  } catch {
    return false; // is-active exits non-zero when the unit isn't active
  }
}

async function run(cfg: Config) {
  // The bot key is loaded only if something needs to sign: HCS posts, paid model calls, or real
  // (non-dry-run) actions. A dry run with no topic and no model can't sign or spend anything.
  const wantsModel = !!(cfg.llm.baseUrl && cfg.llm.model);
  const signs = !!cfg.hcsTopic || (wantsModel && cfg.llm.payWithX402) || !cfg.dryRun;
  const cl = signs ? client(cfg) : null;
  const mirror = new Mirror(cfg.mirrorUrl);
  const log: Log = cfg.hcsTopic && cl ? new HcsLog(cl.c, cfg.hcsTopic) : new ConsoleLog();
  const payments: Payment[] = [];
  const llm = wantsModel && (cl || !cfg.llm.payWithX402) ? llmFor(cfg, cl?.key as ReturnType<typeof loadKey>, payments) : undefined;
  const harb = cfg.harbCmd ? new HarbProcess(cfg.harbCmd) : undefined;
  const tail = new Tail(cfg.harbLog);
  tail.onSwitch = (p) => console.log(`[tail] following new harb run ${p}`);
  const approve = cl ? () => reapprove(cfg, cl.c) : undefined;
  const unit = cfg.harbUnit;
  const sup = new Supervisor({ cfg, read: () => tail.read(), log, mirror, llm, approve, harb, payments, unitActive: unit && !harb ? () => unitActive(unit) : undefined });

  console.log(
    `harb-supervisor: account ${cfg.account}, log ${tail.current ?? `(nothing matches ${cfg.harbLog} yet)`}, ` +
      `${harb ? "running harb" : `watching only${unit ? ` (unit ${unit})` : ""}`}, key ${cl ? "loaded" : "NOT loaded (cannot sign or spend)"}, ` +
      `${llm ? `model ${cfg.llm.model}${cfg.llm.payWithX402 ? " (paid per call over x402)" : ""}` : "no model (rules only)"}, ` +
      `review every ${cfg.reviewEveryMin} min, ${cfg.hcsTopic ? `HCS topic ${cfg.hcsTopic}` : "no HCS topic (printing instead)"}${cfg.dryRun ? ", DRY RUN" : ""}`,
  );
  await log.write({
    v: 1,
    kind: "start",
    t: new Date().toISOString(),
    who: "supervisor",
    managed: !!harb,
    model: llm ? cfg.llm.model : null,
    review_min: cfg.reviewEveryMin,
  });
  if (harb) harb.start();

  let stopping = false;
  const shutdown = async () => {
    if (stopping) return;
    stopping = true;
    console.log("stopping...");
    await sup.flushFills().catch(() => {});
    if (harb) await harb.stop();
    cl?.c.close();
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  for (;;) {
    await sup.tick();
    await new Promise((r) => setTimeout(r, 2000));
  }
}

async function reviewNow(cfg: Config, paid: boolean) {
  const path = resolveNewest(cfg.harbLog);
  if (!path) throw new Error(`Nothing matches ${cfg.harbLog}`);
  const lines = readFileSync(path, "utf8").split("\n");
  const events = lines.map(parseLine).filter((e) => e !== null);
  // Only the latest harb run, and only the last review period of it.
  const lastStart = events.map((e) => e.kind).lastIndexOf("start");
  const run = lastStart >= 0 ? events.slice(lastStart) : events;
  if (!run.length) throw new Error(`No harb events in ${path}`);
  const end = tsec(run[run.length - 1]);
  const from = end - cfg.reviewEveryMin * 60;
  const window = run.filter((e) => tsec(e) >= from);

  const payments: Payment[] = [];
  // A model call can cost money (x402), so review-now uses the rules unless asked with --paid.
  const llm = paid && cfg.llm.baseUrl && cfg.llm.model ? llmFor(cfg, loadKey(cfg.keyFile), payments) : undefined;
  if (!paid && cfg.llm.baseUrl) console.log("(rules only; add --paid to ask the model, which may cost an x402 payment)");
  const sup = new Supervisor({
    cfg: { ...cfg, dryRun: true },
    read: () => [],
    log: new ConsoleLog(),
    mirror: new Mirror(cfg.mirrorUrl),
    llm,
    payments,
    now: () => end,
  });
  for (const e of window) sup.watch.add(e);
  sup.watch.win.since = Math.max(from, tsec(run[0]));
  sup.watch.takeFills();
  sup.watch.takeFailures();
  await sup.review();
}

/**
 * Feeds finished harb logs through the supervisor on their own clock (rules only, dry run, printed):
 * shows what it would have flagged and done on real data. Costs nothing.
 */
async function replay(cfg: Config, files: string[]) {
  for (const f of files) {
    const events = readFileSync(f, "utf8").split("\n").map(parseLine).filter((e) => e !== null);
    if (!events.length) continue;
    console.log(`== ${f}: ${events.length} events`);
    let now = tsec(events[0]);
    let i = 0;
    const read = () => {
      const out = [];
      while (i < events.length && tsec(events[i]) <= now) out.push(events[i++]);
      return out;
    };
    const sup = new Supervisor({ cfg: { ...cfg, dryRun: true, ledgerFills: false }, read, log: new ConsoleLog(), mirror: new Mirror(cfg.mirrorUrl), now: () => now });
    const end = tsec(events[events.length - 1]);
    for (; now <= end + 300; now += 2) await sup.tick();
  }
}

async function main() {
  const cfg = loadConfig();
  const cmd = process.argv[2] ?? "run";
  if (cmd === "run") return run(cfg);
  if (cmd === "replay") return replay(cfg, process.argv.slice(3));
  if (cmd === "review-now") return reviewNow(cfg, process.argv.includes("--paid"));
  if (cmd === "allowance") {
    const a = await readAllowance(cfg, new Mirror(cfg.mirrorUrl));
    if (!a) throw new Error("Couldn't read allowances from the mirror node");
    console.log(`router ${cfg.allowance.router} may still spend ${a.usdc.toLocaleString()} USDC and ${a.whbar.toLocaleString()} WHBAR from ${cfg.account}${a.low ? " (LOW)" : ""}`);
    return;
  }
  if (cmd === "topic:create") {
    const { c } = client(cfg);
    const id = await createTopic(c, `harb ${cfg.account}: decisions, costs and fills`);
    console.log(`Created topic ${id}. Put HCS_TOPIC_ID=${id} in .env`);
    console.log(`https://hashscan.io/${cfg.network}/topic/${id}`);
    c.close();
    return;
  }
  console.log("commands: run | review-now | allowance | topic:create");
  process.exitCode = 1;
}

main().catch((e) => {
  console.error((e as Error).message);
  process.exit(1);
});
