// Follows harb's log file like `tail -f`: reads new complete lines as they're appended and
// starts over if the file is replaced or truncated.
//
// The path may contain `*` in its components (e.g. ~/harb/runs/live_tok_*/harb.jsonl): every launch
// of harb writes a new run directory, so the tail re-resolves the pattern every few seconds and
// switches to the newest match (by modification time), reading the new run from its first line.
import { closeSync, openSync, readdirSync, readSync, statSync } from "node:fs";
import { join, sep } from "node:path";
import { parseLine, type HarbEvent } from "./events.js";

const RESOLVE_EVERY_S = 10;

/** Newest file (by mtime) matching a path whose components may contain `*`. null if none. */
export function resolveNewest(pattern: string): string | null {
  if (!pattern.includes("*")) return pattern;
  const abs = pattern.startsWith(sep);
  const parts = pattern.split(sep).filter((p) => p !== "");
  let cands = [abs ? sep : "."];
  for (const part of parts) {
    const next: string[] = [];
    if (!part.includes("*")) {
      for (const c of cands) next.push(join(c, part));
    } else {
      const re = new RegExp("^" + part.split("*").map((x) => x.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*") + "$");
      for (const c of cands) {
        try {
          for (const n of readdirSync(c)) if (re.test(n)) next.push(join(c, n));
        } catch {
          /* not a directory or unreadable */
        }
      }
    }
    cands = next;
  }
  let best: string | null = null;
  let bestM = -1;
  for (const c of cands) {
    try {
      const st = statSync(c);
      if (st.isFile() && st.mtimeMs > bestM) {
        best = c;
        bestM = st.mtimeMs;
      }
    } catch {
      /* gone */
    }
  }
  return best;
}

export class Tail {
  private pos = 0;
  private buf = "";
  private ino = -1;
  private path: string | null;
  private lastResolve = 0;
  /** Called when the tail moves to another file (a new harb run). */
  onSwitch: (path: string) => void = () => {};

  /** fromStart=false skips what's already in the file at startup (it is history, not news). */
  constructor(
    private pattern: string,
    fromStart = false,
    private nowMs: () => number = Date.now,
  ) {
    this.path = resolveNewest(pattern);
    this.lastResolve = this.nowMs();
    if (!this.path) return;
    try {
      const st = statSync(this.path);
      this.pos = fromStart ? 0 : st.size;
      this.ino = st.ino;
    } catch {
      this.pos = 0;
    }
  }

  get current() {
    return this.path;
  }

  read(): HarbEvent[] {
    const out: HarbEvent[] = [];
    if (this.pattern.includes("*") && this.nowMs() - this.lastResolve >= RESOLVE_EVERY_S * 1000) {
      this.lastResolve = this.nowMs();
      const p = resolveNewest(this.pattern);
      if (p && p !== this.path) {
        if (this.path) out.push(...this.readPath(this.path)); // finish the old run first
        this.path = p;
        this.pos = 0; // a new run: read it from the start
        this.buf = "";
        this.ino = -1;
        this.onSwitch(p);
      }
    }
    if (this.path) out.push(...this.readPath(this.path));
    return out;
  }

  private readPath(path: string): HarbEvent[] {
    let st;
    try {
      st = statSync(path);
    } catch {
      return [];
    }
    if (this.ino === -1) this.ino = st.ino;
    if (st.ino !== this.ino || st.size < this.pos) {
      this.pos = 0; // replaced or truncated
      this.buf = "";
      this.ino = st.ino;
    }
    if (st.size === this.pos) return [];
    const fd = openSync(path, "r");
    try {
      const len = st.size - this.pos;
      const chunk = Buffer.alloc(len);
      readSync(fd, chunk, 0, len, this.pos);
      this.pos = st.size;
      this.buf += chunk.toString("utf8");
    } finally {
      closeSync(fd);
    }
    const lines = this.buf.split("\n");
    this.buf = lines.pop() ?? ""; // keep a partial last line for next time
    const out: HarbEvent[] = [];
    for (const l of lines) {
      const e = parseLine(l);
      if (e) out.push(e);
    }
    return out;
  }
}
