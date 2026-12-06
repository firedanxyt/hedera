// Decision replay: open with openReplay(trade, list) -> fetches /replay?tx= and plays the decision step by step.
(() => {
const css = `
#rp{position:fixed;inset:0;background:#05070acc;z-index:50;display:none;align-items:center;justify-content:center}
#rp .box{width:min(1320px,96vw);max-height:94vh;overflow:auto;background:#121720;border:1px solid #273142;border-radius:12px;padding:14px 16px}
#rp .hd{display:flex;align-items:center;gap:12px;margin-bottom:10px}
#rp .hd h2{font-size:15px;margin:0;font-weight:600}
#rp .hd .x{margin-left:auto;display:flex;gap:6px}
#rp button{background:#1c2430;border:1px solid #2b3647;color:#d9dee6;border-radius:7px;padding:5px 10px;font:inherit;cursor:pointer}
#rp button:hover{background:#243042}
#rp .bd{display:grid;grid-template-columns:1fr 390px;gap:14px}
#rp svg{width:100%;height:auto;display:block;background:#0e1219;border-radius:8px}
#rp .ctl{display:flex;align-items:center;gap:10px;margin-top:8px;color:#8792a2;font-size:12px}
#rp .ctl input[type=range]{flex:1}
#rp .steps{display:flex;flex-direction:column;gap:8px;max-height:640px;overflow:auto;padding-right:4px}
#rp .st{border:1px solid #232c3a;border-radius:9px;padding:9px 11px;opacity:.28;transition:opacity .25s,border-color .25s;font-size:12.5px;line-height:1.45}
#rp .st.on{opacity:1} #rp .st.cur{border-color:#f0b429}
#rp .st .h{display:flex;justify-content:space-between;font-weight:600;margin-bottom:3px} #rp .st .h span{color:#8792a2;font-weight:400;font-variant-numeric:tabular-nums}
#rp .st code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace;color:#cdd5df;background:#1a212c;padding:1px 4px;border-radius:4px}
#rp .g{color:#2fbf71} #rp .r{color:#f0545c} #rp .m{color:#8792a2} #rp .y{color:#f0b429} #rp .b{color:#4c9aff}
#rp .lgd{display:flex;gap:14px;flex-wrap:wrap;color:#8792a2;font-size:11.5px;margin:6px 2px 0}
#rp .lgd i{display:inline-block;width:12px;height:3px;border-radius:2px;margin-right:5px;vertical-align:middle}
`;
document.head.appendChild(Object.assign(document.createElement('style'), {textContent: css}));
const root = Object.assign(document.createElement('div'), {id: 'rp'});
root.innerHTML = `<div class="box"><div class="hd"><h2 id="rpT">Decision replay</h2><span class="m" id="rpS"></span>
  <div class="x"><button id="rpPrev">← prev</button><button id="rpNext">next →</button><button id="rpClose">close ✕</button></div></div>
  <div class="bd"><div><svg id="rpSvg" viewBox="0 0 900 470"></svg>
  <div class="ctl"><button id="rpPlay">▶ play</button><select id="rpSpd"><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option></select>
  <input type="range" id="rpScrub" min="0" max="1000" value="0"><span id="rpNow" style="width:120px;text-align:right;font-variant-numeric:tabular-nums"></span></div>
  <div class="lgd"><span><i style="background:#f0b429"></i>fair value</span><span><i style="background:#f0b42933;height:8px"></i>no-trade band (between the buy and sell lines)</span>
  <span><i style="background:#4c9aff"></i>pool price (on chain)</span><span><i style="background:#4c9aff;opacity:.5"></i>pool as the bot saw it</span>
  <span><i style="background:#9aa4b1;width:6px;height:6px;border-radius:50%"></i>Binance trades (on the fair-value scale; green = buyer, red = seller)</span></div></div>
  <div class="steps" id="rpSteps"></div></div></div>`;
document.body.appendChild(root);
const $ = id => document.getElementById(id);
const CT = -6 * 3600;
const clock = t => { const d = new Date((t + CT) * 1000); return d.toISOString().slice(11, 23); };
const bp = (v, d = 1) => (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(d) + ' bp';
const f5 = v => v.toFixed(5), f6 = v => v.toFixed(6);
const ms = v => (v >= 0 ? '+' : '−') + Math.abs(v * 1000).toFixed(0) + ' ms';
let D = null, list = [], idx = -1, steps = [], X = null, play = false, ph = 0, raf = 0, last = 0, extra = {};

function scale(lo, hi, z0, z1) { // piecewise x: [lo,z0] 30% · [z0,z1] 45% slow-motion · [z1,hi] 25%
  const L = 60, W = 900 - 60 - 20, a = L + W * .30, b = L + W * .75;
  const f = t => t <= z0 ? L + (t - lo) / (z0 - lo) * (a - L) : t <= z1 ? a + (t - z0) / (z1 - z0) * (b - a) : b + (t - z1) / (hi - z1) * (L + W - b);
  f.inv = x => x <= a ? lo + (x - L) / (a - L) * (z0 - lo) : x <= b ? z0 + (x - a) / (b - a) * (z1 - z0) : z1 + (x - b) / (L + W - b) * (hi - z1);
  f.a = a; f.b = b; f.L = L; f.R = L + W; return f;
}

function build() {
  const d = D.decision, s = D.sent, te = d.t_ex, F = D.F, m = D.m_bp / 1e4, dir = d.dir, ok = s.status === 'SUCCESS';
  const cons = s.cons_ns / 1e9, send = s.send_ns / 1e9, recv = d.t_recv, seenT = d.t_recv - d.seen_age_s;
  const lo = Math.max(D.window[0] - te, Math.min(-12, seenT - te - 2)), z0 = -0.6, z1 = Math.max(cons - te, 0.2) + 0.6, hi = z1 + 9;
  X = {x: scale(lo, hi, z0, z1), lo, hi, z0, z1};
  // series relative to the trigger trade
  const bn = D.binance.map(r => ({t: r[0] - te, px: r[1], side: r[2], q: r[3], mid: r[4], fair: r[5]})).filter(r => r.t >= lo && r.t <= hi);
  const pool = []; let pre = null;
  for (const p of D.pool) { const t = p[0] - te; if (t < lo) pre = p[1]; else if (t <= hi) pool.push({t, p: p[1], ours: p[2]}); }
  const fair = bn.map(r => ({t: r.t, v: r.fair}));
  // the Binance print(s) in the bot's trigger millisecond; pick the one whose price is the bot's logged one
  const sameMs = D.binance.filter(r => Math.abs(r[0] - te) < 1.5e-3);
  const trigRow = sameMs.length ? sameMs.reduce((a, r) => Math.abs(r[4] / d.R - 1) < Math.abs(a[4] / d.R - 1) ? r : a) : null;
  const fairAt0 = trigRow ? trigRow[5] : null;
  const vals = [...fair.map(r => r.v * (1 + m) / (1 - F)), ...fair.map(r => r.v * (1 - m) * (1 - F)), ...pool.map(r => r.p), d.P_seen, d.Pt];
  if (pre) vals.push(pre); if (ok) vals.push(s.fill_px);
  let ymin = Math.min(...vals), ymax = Math.max(...vals); const pad = (ymax - ymin) * .12 || ymax * 1e-4; ymin -= pad; ymax += pad;
  X.y = v => 30 + (ymax - v) / (ymax - ymin) * 370; X.ymin = ymin; X.ymax = ymax;
  X.bn = bn; X.fair = fair; X.pool = pool; X.pre = pre; X.cons = cons - te; X.send = send - te; X.recv = recv - te; X.seen = seenT - te;
  // steps (time relative to the trigger trade) -----------------------------------------------------------
  const preFix = te < D.fix_t, sideTxt = dir > 0 ? 'buy' : 'sell', U = D.usdt;
  const trig = trigRow;
  const plan = dir > 0 ? d.plan_in_raw / 1e6 : d.plan_in_raw / 1e8;
  const lineName = dir > 0 ? 'buy line' : 'sell line', lineF = dir > 0 ? 'fair × (1 − 6 bp) × (1 − 0.15%)' : 'fair × (1 + 6 bp) ÷ (1 − 0.15%)';
  const dh = s.d_whbar_raw / 1e8, du = s.d_usdc_raw / 1e6;
  const edgeBp = ok ? dir * (d.fair - s.fill_px) / d.fair * 1e4 : null;
  const chk = fairAt0 ? (fairAt0 / d.fair - 1) * 1e4 : null;
  steps = [
    {t: X.seen, h: 'What the bot knows about the pool', b: `The pool last moved to <code>${f6(d.P_seen)}</code> at ${clock(seenT)}. The bot ${d.seen_src === 'self' ? 'knows this from <b>its own</b> previous swap landing' : 'learned this from the Hedera <b>mirror node</b>, which publishes swaps a few seconds late'}. At decision time this view is <b>${d.seen_age_s.toFixed(1)} s old</b>.`},
    {t: 0, h: 'A trade prints on Binance', b: `HBAR trades on Binance at <code>${trig ? trig[1].toFixed(5) : '?'}</code> (${trig ? (trig[2] > 0 ? 'a buyer' : 'a seller') + ' crossed the spread' : ''}). ${preFix ? 'Before the 4:59 PM fix the bot used the <b>last trade price</b> as its Binance price.' : 'The bot\'s Binance price is the <b>midpoint of the last buy and last sell</b>.'} In USD (× USDT <code>${U.toFixed(5)}</code>): <code>${f6(d.R)}</code>.` + (sameMs.length > 1 ? `<br><span class="m">${sameMs.length} trades printed in this same millisecond (a sweep through several prices); the bot reacted to this one.</span>` : '')},
    {t: X.recv, h: 'Fair value', b: `The pool usually trades a little below Binance; the bot measures that gap from the last hour of arbitrage swaps (the <b>premium</b>, now <code>${bp(d.prem_bp)}</code>).<br>fair = <code>${f6(d.R)}</code> × e<sup>${d.prem_bp.toFixed(1)} bp</sup> = <b class="y">${f6(d.fair)}</b>` + (chk != null ? `<br><span class="m">check: rebuilt from Binance = ${f6(fairAt0)} (${bp(chk, 2)} vs the bot's log)</span>` : '')},
    {t: X.recv + 1e-6, h: `Is the pool outside the band?`, b: `${lineName} = ${lineF} = <code>${f6(d.Pt)}</code>.<br>Pool (as seen) <code>${f6(d.P_seen)}</code> is <b class="${dir > 0 ? 'g' : 'r'}">${bp(d.dev_bp)}</b> vs fair → ${dir > 0 ? 'below the buy line: the pool sells HBAR cheap' : 'above the sell line: the pool pays too much for HBAR'} → <b class="${dir > 0 ? 'g' : 'r'}">${sideTxt.toUpperCase()}</b>.`},
    {t: X.recv + 2e-6, h: 'How much', b: `Trade only until the pool reaches the limit <code>${f6(d.Pt)}</code> (beyond it there is no profit after the fee). ` +
      `Room left before the ${dir > 0 ? '+' : '−'}10,000 HBAR cap: <code>${Math.round(d.room).toLocaleString()} HBAR</code>.<br>` +
      `Plan: <b>${plan.toLocaleString(undefined, {maximumFractionDigits: 2})} ${dir > 0 ? 'USDC in' : 'HBAR in'}</b>, estimated profit <code>$${d.val_clip.toFixed(3)}</code> after gas` + (Math.abs(d.val_full - d.val_clip) > 0.001 ? ` (the full move would be worth $${d.val_full.toFixed(3)}; capped)` : '') + ` → above the $0.03 minimum, go.<br><span class="m">decided in ${d.decide_us} µs</span>`},
    {t: X.send, h: 'Signed and sent', b: `Swap signed (${s.sign_us} µs) and sent to node <code>${s.node}</code> with the limit price built in, so it can never fill worse than <code>${f6(d.Pt)}</code>. ${ms(X.send)} after the Binance trade.`},
    {t: X.cons, h: 'Lands on chain', b: `Consensus reached <b>${(s.send_to_cons_ms).toFixed(0)} ms</b> after sending (${ms(X.cons)} after the Binance trade).`},
    ok ? {t: X.cons + 1e-6, h: 'Result', b: `<b class="${dir > 0 ? 'g' : 'r'}">${dir > 0 ? 'Bought' : 'Sold'} ${Math.abs(dh).toLocaleString(undefined, {maximumFractionDigits: 1})} HBAR</b> for ${Math.abs(du).toFixed(2)} USDC at <code>${f6(s.fill_px)}</code> (our all-in price, including the pool's 0.15% fee): <b class="${edgeBp >= 0 ? 'g' : 'r'}">${bp(edgeBp)}</b> better than fair.<br>Gas ${s.fee_hbar.toFixed(4)} HBAR` + (extra.after5 != null ? `<br>5 minutes later fair has moved; vs our price: <b class="${extra.after5 >= 0 ? 'g' : 'r'}">${bp(extra.after5)}</b>` : '')}
       : {t: X.cons + 1e-6, h: 'Result: reverted', b: `<b class="r">No fill.</b> By the time ours landed, ${s.revert === 'SPL' ? 'another trader had already moved the pool past our limit price, so the swap stopped instead of filling at a worse price' : 'the swap failed (' + s.revert + ')'}. Cost: gas only, ${s.fee_hbar.toFixed(4)} HBAR.`},
  ];
  const nb = D.blocked.length, nt = D.takes.length;
  if (nb || nt > 1) steps.push({t: hi, h: 'Around this moment', b: `${nt} take decision(s) in this window` + (nb ? `; the cap blocked ${nb} more` : '') + `. Other fills of ours nearby: ${D.other_trades.filter(x => x.ok).length}.`});
  $('rpSteps').innerHTML = steps.map((s, i) => `<div class="st" id="st${i}"><div class="h">${s.h}<span>${s.t >= hi ? '' : ms(s.t)}</span></div>${s.b}</div>`).join('');
  steps.forEach((s, i) => $('st' + i).onclick = () => { ph = Math.min(1, (X.x(s.t) - X.x.L) / (X.x.R - X.x.L) + .002); draw(); });
  const tr = D.trade;
  $('rpT').innerHTML = `Decision replay · <span class="${dir > 0 ? 'g' : 'r'}">${dir > 0 ? 'BUY' : 'SELL'}</span> ${ok ? Math.abs(dh).toLocaleString(undefined, {maximumFractionDigits: 0}) + ' HBAR' : '(reverted)'}`;
  $('rpS').textContent = clock(te) + ' CT · ' + (idx + 1) + ' of ' + list.length;
}

function draw() {
  if (!X) return;
  const x = X.x, y = X.y, tPh = x.inv(X.x.L + ph * (X.x.R - X.x.L));
  const vis = t => t <= tPh, F = D.F, m = D.m_bp / 1e4, d = D.decision, s = D.sent, ok = s.status === 'SUCCESS', dir = d.dir;
  const col = dir > 0 ? '#2fbf71' : '#f0545c';
  let g = `<defs><clipPath id="cp"><rect x="0" y="0" width="${x(tPh)}" height="470"/></clipPath></defs>`;
  // slow-motion zone + axes
  g += `<rect x="${x.a}" y="22" width="${x.b - x.a}" height="386" fill="#ffffff06"/><text x="${(x.a + x.b) / 2}" y="18" fill="#5c6672" font-size="11" text-anchor="middle">slow motion · ${((X.z1 - X.z0) * 1000).toFixed(0)} ms</text>`;
  for (let k = 0; k <= 4; k++) { const v = X.ymin + (X.ymax - X.ymin) * k / 4; g += `<line x1="${x.L}" x2="${x.R}" y1="${y(v)}" y2="${y(v)}" stroke="#1a212b"/><text x="${x.L - 6}" y="${y(v) + 4}" fill="#5c6672" font-size="10.5" text-anchor="end">${v.toFixed(5)}</text>`; }
  const ticks = [X.lo, -6, -3, X.z0, 0, X.z1, X.z1 + 3, X.z1 + 6, X.hi].filter((v, i, a) => v >= X.lo && v <= X.hi && a.indexOf(v) === i).sort((a, b) => a - b);
  let lastX = -99;
  for (const t of ticks) { const px = x(t); if (px - lastX < 52) continue; lastX = px;
    g += `<text x="${px}" y="424" fill="#5c6672" font-size="10.5" text-anchor="middle">${Math.abs(t) < 1 ? (t * 1000).toFixed(0) + ' ms' : t.toFixed(1) + ' s'}</text>`; }
  g += `<g clip-path="url(#cp)">`;
  // band between buy and sell lines
  if (X.fair.length) {
    const up = X.fair.map(r => `${x(r.t)},${y(r.v * (1 + m) / (1 - F))}`), dn = X.fair.slice().reverse().map(r => `${x(r.t)},${y(r.v * (1 - m) * (1 - F))}`);
    const lastT = X.hi, lv = X.fair.at(-1).v;
    g += `<polygon points="${up.join(' ')} ${x(lastT)},${y(lv * (1 + m) / (1 - F))} ${x(lastT)},${y(lv * (1 - m) * (1 - F))} ${dn.join(' ')}" fill="#f0b42918"/>`;
    const st = a => { let p = '', prev = null; for (const r of a) { if (prev != null) p += ` ${x(r.t)},${y(prev)}`; p += ` ${x(r.t)},${y(r.v)}`; prev = r.v; } return p + ` ${x(lastT)},${y(prev)}`; };
    g += `<polyline points="${st(X.fair.map(r => ({t: r.t, v: r.v * (1 + m) / (1 - F)})))}" fill="none" stroke="#f0545c" stroke-width="1" stroke-dasharray="3 3" opacity=".7"/>`;
    g += `<polyline points="${st(X.fair.map(r => ({t: r.t, v: r.v * (1 - m) * (1 - F)})))}" fill="none" stroke="#2fbf71" stroke-width="1" stroke-dasharray="3 3" opacity=".7"/>`;
    g += `<polyline points="${st(X.fair)}" fill="none" stroke="#f0b429" stroke-width="2"/>`;
  }
  // Binance trades (on the fair scale)
  for (const r of X.bn) g += `<circle cx="${x(r.t)}" cy="${y(r.fair)}" r="${Math.min(4, 1.4 + Math.sqrt(r.q) / 60)}" fill="${r.side > 0 ? '#2fbf71' : '#f0545c'}" opacity=".45"/>`;
  // pool (true, on chain) as a step line
  { let p = '', prev = X.pre != null ? X.pre : (X.pool[0] && X.pool[0].p);
    if (prev != null) { p = `${x(X.lo)},${y(prev)}`; for (const r of X.pool) { p += ` ${x(r.t)},${y(prev)} ${x(r.t)},${y(r.p)}`; prev = r.p; } p += ` ${x(X.hi)},${y(prev)}`; }
    g += `<polyline points="${p}" fill="none" stroke="#4c9aff" stroke-width="2"/>`;
    for (const r of X.pool) g += `<circle cx="${x(r.t)}" cy="${y(r.p)}" r="2.5" fill="#4c9aff"/>`; }
  // what the bot saw: P_seen from the time it saw it until the decision
  g += `<line x1="${x(Math.max(X.seen, X.lo))}" x2="${x(X.recv)}" y1="${y(d.P_seen)}" y2="${y(d.P_seen)}" stroke="#4c9aff" stroke-width="5" opacity=".28"/>`;
  // limit and fill
  g += `<line x1="${x(X.recv)}" x2="${x(X.cons)}" y1="${y(d.Pt)}" y2="${y(d.Pt)}" stroke="${col}" stroke-width="1.5" stroke-dasharray="5 3"/>`;
  if (vis(X.recv)) g += `<text x="${x(X.recv) + 6}" y="${y(d.Pt) + (dir > 0 ? 14 : -6)}" fill="${col}" font-size="11">limit ${f5(d.Pt)}</text>`;
  if (ok) g += `<circle cx="${x(X.cons)}" cy="${y(s.fill_px)}" r="7" fill="${col}" stroke="#0e1219" stroke-width="2"/><text x="${x(X.cons) + 10}" y="${y(s.fill_px) + 4}" fill="${col}" font-size="11.5" font-weight="600">${dir > 0 ? 'bought' : 'sold'} @ ${f5(s.fill_px)} (incl. fee)</text>`;
  else g += `<text x="${x(X.cons) + 8}" y="${y(d.Pt) + 4}" fill="#f0545c" font-size="11.5">✕ reverted</text>`;
  for (const o of D.other_trades.filter(o => o.ok)) { const t = o.t - D.decision.t_ex; if (t >= X.lo && t <= X.hi) g += `<circle cx="${x(t)}" cy="${y(o.px)}" r="4.5" fill="none" stroke="${o.dir > 0 ? '#2fbf71' : '#f0545c'}" stroke-width="1.5"/>`; }
  g += `</g>`;
  // event markers
  const ev = [[0, 'Binance trade', '#f0b429'], [X.send, 'sent', '#cdd5df'], [X.cons, ok ? 'on chain: filled' : 'on chain: reverted', col]];
  ev.forEach(([t, lab, c], i) => { if (!vis(t)) return; g += `<line x1="${x(t)}" x2="${x(t)}" y1="28" y2="404" stroke="${c}" stroke-width="1" stroke-dasharray="2 3" opacity=".75"/><text x="${x(t) + 4}" y="${40 + i * 14}" fill="${c}" font-size="11">${lab}</text>`; });
  // playhead
  g += `<line x1="${x(tPh)}" x2="${x(tPh)}" y1="22" y2="408" stroke="#ffffff" stroke-width="1.2" opacity=".55"/>`;
  $('rpSvg').innerHTML = g;
  $('rpNow').textContent = (Math.abs(tPh) < 1 ? (tPh * 1000).toFixed(0) + ' ms' : tPh.toFixed(2) + ' s');
  $('rpScrub').value = Math.round(ph * 1000);
  let cur = -1; steps.forEach((s, i) => { const on = s.t <= tPh + 1e-9; $('st' + i).classList.toggle('on', on); if (on) cur = i; });
  steps.forEach((s, i) => $('st' + i).classList.toggle('cur', i === cur));
  if (cur >= 0 && play) $('st' + cur).scrollIntoView({block: 'nearest'});
}

function loop(ts) {
  if (!play) return;
  const dt = last ? (ts - last) / 1000 : 0; last = ts;
  ph = Math.min(1, ph + dt * +$('rpSpd').value / 14); draw();
  if (ph >= 1) { play = false; $('rpPlay').textContent = '↺ replay'; return; }
  raf = requestAnimationFrame(loop);
}
function toggle() { if (!X) return; if (ph >= 1) ph = 0; play = !play; $('rpPlay').textContent = play ? '❚❚ pause' : '▶ play'; last = 0; if (play) raf = requestAnimationFrame(loop); }

async function load(i) {
  idx = i; const tr = list[i]; play = false; cancelAnimationFrame(raf); ph = 0; X = null;
  extra = {after5: tr._after5};
  $('rpPlay').textContent = '▶ play'; $('rpSteps').innerHTML = '<div class="m">loading the bot\'s decision and the Binance / pool data around it…</div>'; $('rpSvg').innerHTML = '';
  $('rpT').textContent = 'Decision replay'; $('rpS').textContent = '';
  try {
    D = await (await fetch('/replay?tx=' + encodeURIComponent(tr.txid))).json();
    if (D.error) { $('rpSteps').innerHTML = `<div class="st on">${D.error}</div>`; return; }
    build(); draw(); toggle();
  } catch (e) { $('rpSteps').innerHTML = `<div class="st on">could not load: ${e}</div>`; }
}
window.openReplay = (trade, all) => {
  list = all.filter(x => x.src !== 'chain'); const i = list.findIndex(x => x.txid === trade.txid);
  root.style.display = 'flex'; if (i < 0) { $('rpSteps').innerHTML = '<div class="st on">This trade happened while the bot could not log (disk full), so there is no decision record to replay.</div>'; $('rpSvg').innerHTML = ''; return; }
  history.replaceState(null, '', '#replay=' + encodeURIComponent(trade.txid)); load(i);
};
const close = () => { play = false; cancelAnimationFrame(raf); root.style.display = 'none'; history.replaceState(null, '', location.pathname); };
$('rpClose').onclick = close; root.onclick = e => { if (e.target === root) close(); };
$('rpPlay').onclick = toggle;
const go = j => { history.replaceState(null, '', '#replay=' + encodeURIComponent(list[j].txid)); load(j); };
$('rpPrev').onclick = () => idx > 0 && go(idx - 1);
$('rpNext').onclick = () => idx < list.length - 1 && go(idx + 1);
$('rpScrub').oninput = e => { ph = +e.target.value / 1000; play = false; $('rpPlay').textContent = '▶ play'; draw(); };
document.addEventListener('keydown', e => { if (root.style.display !== 'flex') return;
  if (e.key === 'Escape') close(); else if (e.key === ' ') { e.preventDefault(); toggle(); }
  else if (e.key === 'ArrowLeft') $('rpPrev').click(); else if (e.key === 'ArrowRight') $('rpNext').click(); });
})();
