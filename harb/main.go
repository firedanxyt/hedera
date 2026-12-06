// harb: live test of policy A (take the arb on the SaucerSwap V2 USDC/WHBAR 0.15% pool, exit on the opposite arb).
//
// Same model as the replay (hedera/lp1.py POLICY=A):
//
//	Binance HBARUSDT mid proxy (mean of last buy- and sell-aggressor price, both <= 30 s old) x Coinbase USDT-USD,
//	premium = 0.5 * (weighted median over arber buys + over arber sells) of ln(post-swap pool mid / Binance mid at cons - 0.25 s),
//	weights sqrt(usd) * exp(-age / TAU), swaps seen >= OBS s ago, >= 3 per side, recomputed every 5 s; fair = mid * exp(premium).
//	Take when pool price < fair*(1-m)*(1-F) (buy HBAR) or > fair*(1+m)/(1-F) (sell HBAR), sized to move the pool to that price,
//	clipped by the inventory cap and balances, only if value at fair - gas > $0.03. One take in flight at a time.
//
// Pool state comes from the mirror node (4-7 s behind consensus) plus our own landed swaps. Every swap carries
// sqrtPriceLimitX96 = the take price, so a stale view can only cause a miss (revert, gas paid), never a fill worse than the limit.
//
//	harb run   -mode shadow|live ...     (live also needs HARB_LIVE=1 in the environment)
//	harb calldata-test                    re-encode a real arber exactInputSingle call and compare byte for byte
//	harb simulate -from 0xEVM -dir buy|sell -amt RAW -limit PRICE   free eth_call of our calldata on the mirror node
//
// Logs: one JSON line per event to -out (decisions, sends, receipts, heartbeats); a readable line per event to stdout.
package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"math/big"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
	hiero "github.com/hiero-ledger/hiero-sdk-go/v2/sdk"
)

const (
	mirror        = "https://mainnet-public.mirrornode.hedera.com"
	poolID        = "0.0.3964804"
	routerID      = "0.0.3949434"
	usdcID        = "0.0.456858"
	whbarID       = "0.0.1456986"
	whbarHelperID = "0.0.1456985" // SaucerSwap WHBAR helper: deposit() wraps, withdraw(uint256) unwraps
	topicSw       = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
	F             = 0.0015
	feeTier       = 1500
	gasSwap       = 0.015 // $ per swap attempt (measured 0.21-0.34 HBAR); replay G_SWAP
	minPi         = 0.03
)

var (
	mode     = flag.String("mode", "shadow", "shadow | live")
	mTakeBp  = flag.Float64("m", 6, "take margin beyond fee, bp")
	capHB    = flag.Float64("cap", 2000, "inventory cap, HBAR deviation from start")
	tau      = flag.Float64("tau", 3600, "premium half-life-ish (exp decay) s")
	obs      = flag.Float64("obs", 3, "premium uses swaps at least this old, s")
	arbFile  = flag.String("arbers", "arbers.json", "arber accounts (beat2.classify)")
	outPath  = flag.String("out", "harb.jsonl", "event log")
	acctStr  = flag.String("account", "0.0.10976181", "our account")
	keyFile  = flag.String("key", os.Getenv("HOME")+"/.hlat_key", "key file")
	nodesStr = flag.String("nodes", "0.0.36,0.0.21,0.0.18", "consensus nodes to send to (Frankfurt-best from the hlat probe)")
	cacheF   = flag.String("fromcache", os.Getenv("HOME")+"/harb/fromcache.txt", "tx hash -> sender cache (persists across runs)")
	warmS    = flag.Float64("warm", 4, "live: keep-alive cost query to every send node this often, s (nodes drop idle connections at ~10 s)")
	maxFly   = flag.Int("maxfly", 3, "live: max sends in flight (unresolved) at once")
	gasLimit = flag.Uint64("gas", 300000, "gas limit (arbers use 300000 for exactInputSingle)")
	stopUSD  = flag.Float64("stop", 20, "live: stop sending when P&L vs start (at fair) < -stop $")
	hb0Flag  = flag.Float64("hb0", -1, "WHBAR inventory baseline for -cap (e.g. the original start balance after a restart); -1 = balance at start")
	feeCap   = flag.Float64("feecap", 0, "live: stop sending when fees paid since start > this $ (0 = no fee cap: the -stop P&L stop already counts fees)")
	paperU   = flag.Float64("paper_usdc", 100, "shadow: paper USDC")
	paperH   = flag.Float64("paper_hbar", 2000, "shadow: paper HBAR (WHBAR)")
)

// ---------- logging ----------
var logMu sync.Mutex
var logF *os.File

func emit(kind string, m map[string]any, human string) {
	m["kind"] = kind
	m["t_ns"] = time.Now().UnixNano()
	b, _ := json.Marshal(m)
	logMu.Lock()
	logF.Write(append(b, '\n'))
	if human != "" {
		fmt.Printf("%s %-9s %s\n", time.Now().UTC().Format("15:04:05.000"), kind, human)
	}
	logMu.Unlock()
}

// ---------- http ----------
var hc = &http.Client{Timeout: 10 * time.Second}

func getJSON(url string, v any) error {
	var last error
	for k := 0; k < 4; k++ {
		r, err := hc.Get(url)
		if err == nil {
			if r.StatusCode == 200 {
				err = json.NewDecoder(r.Body).Decode(v)
				r.Body.Close()
				if err == nil {
					return nil
				}
			} else {
				err = fmt.Errorf("http %d", r.StatusCode)
				r.Body.Close()
			}
		}
		last = err
		time.Sleep(time.Duration(300*(k+1)) * time.Millisecond)
	}
	return last
}

// ---------- Binance mid proxy ----------
// binTrade decodes a Binance trade (ws @trade) or aggTrade (REST).  encoding/json matches keys case-insensitively, so every
// key Binance sends that differs from a field only by case needs its own field: without BestMatch the always-true "M" was
// folded onto M ("m", buyer is maker) and every trade parsed as an aggressive sell (mid = last trade price, fixed 12-05);
// without ID the trade id "t" lands on T until "T" overwrites it (order-dependent).
type binTrade struct {
	P         string `json:"p"`
	T         int64  `json:"T"` // trade time ms
	M         bool   `json:"m"` // buyer is maker -> aggressive SELL
	BestMatch bool   `json:"M"`
	ID        int64  `json:"t"`
	E         string `json:"e"`
	EvT       int64  `json:"E"`
}

type midPt struct {
	T   float64 // exchange time s
	Mid float64 // USD
}

type feed struct {
	mu                sync.Mutex
	lastBuy, lastSell float64
	tBuy, tSell       float64
	usdt              float64
	hist              []midPt // mid history (USD) for premium lookups
	cur               midPt
}

func (f *feed) onTrade(t, px float64, buyAggr bool) (midPt, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if buyAggr {
		f.lastBuy, f.tBuy = px, t
	} else {
		f.lastSell, f.tSell = px, t
	}
	mid := px
	if f.tBuy > 0 && f.tSell > 0 && t-f.tBuy <= 30 && t-f.tSell <= 30 {
		mid = 0.5 * (f.lastBuy + f.lastSell)
	}
	u := f.usdt
	if u == 0 {
		u = 1
	}
	p := midPt{t, mid * u}
	changed := p.Mid != f.cur.Mid
	f.cur = p
	f.hist = append(f.hist, p)
	if len(f.hist) > 400000 { // keep ~6 h at peak rates
		f.hist = append([]midPt(nil), f.hist[len(f.hist)-300000:]...)
	}
	return p, changed
}

func (f *feed) at(t float64) float64 { // last mid at or before t (exchange time), NaN if none
	f.mu.Lock()
	defer f.mu.Unlock()
	i := sort.Search(len(f.hist), func(i int) bool { return f.hist[i].T > t }) - 1
	if i < 0 {
		return math.NaN()
	}
	return f.hist[i].Mid
}

func (f *feed) usdtLoop() {
	for {
		var d struct {
			Price string `json:"price"`
		}
		if err := getJSON("https://api.exchange.coinbase.com/products/USDT-USD/ticker", &d); err == nil {
			if v, err := strconv.ParseFloat(d.Price, 64); err == nil && v > 0.9 && v < 1.1 {
				f.mu.Lock()
				f.usdt = v
				f.mu.Unlock()
			}
		}
		time.Sleep(60 * time.Second)
	}
}

// bootstrap: Binance aggTrades for the last `secs` seconds (m=true -> buyer is maker -> sell aggressor)
func (f *feed) bootstrap(secs float64) int {
	end := time.Now().UnixMilli()
	from := end - int64(secs*1000)
	n := 0
	for from < end {
		var d []binTrade
		u := fmt.Sprintf("https://api.binance.com/api/v3/aggTrades?symbol=HBARUSDT&startTime=%d&endTime=%d&limit=1000", from, min64(from+3600000, end))
		if err := getJSON(u, &d); err != nil {
			fmt.Println("binance bootstrap err", err)
			time.Sleep(time.Second)
			continue
		}
		if len(d) == 0 {
			from = min64(from+3600000, end)
			continue
		}
		for _, x := range d {
			px, _ := strconv.ParseFloat(x.P, 64)
			f.onTrade(float64(x.T)/1000, px, !x.M)
			n++
		}
		from = d[len(d)-1].T + 1
	}
	return n
}

func min64(a, b int64) int64 {
	if a < b {
		return a
	}
	return b
}

func (f *feed) ws(onMid func(midPt, float64)) {
	for {
		c, _, err := websocket.DefaultDialer.Dial("wss://stream.binance.com:9443/ws/hbarusdt@trade", nil)
		if err != nil {
			emit("feed_err", map[string]any{"err": err.Error()}, "binance dial: "+err.Error())
			time.Sleep(2 * time.Second)
			continue
		}
		for {
			_, msg, err := c.ReadMessage()
			if err != nil {
				emit("feed_err", map[string]any{"err": err.Error()}, "binance read: "+err.Error())
				break
			}
			recv := float64(time.Now().UnixNano()) / 1e9
			var tr binTrade
			if json.Unmarshal(msg, &tr) != nil || tr.P == "" {
				continue
			}
			px, _ := strconv.ParseFloat(tr.P, 64)
			if p, ch := f.onTrade(float64(tr.T)/1000, px, !tr.M); ch {
				onMid(p, recv)
			}
		}
		c.Close()
		time.Sleep(time.Second)
	}
}

// ---------- pool state + swap tape ----------
type swap struct {
	Cons     float64
	ConsStr  string
	U, H     float64 // pool deltas: USDC raw, WHBAR raw (signed, pool perspective)
	S        float64 // sqrtPriceX96 / 2^96 after the swap
	L        float64
	From     string
	TxHash   string
	fromDone bool
}

type pool struct {
	mu    sync.Mutex
	tape  []*swap
	last  string // last consensus timestamp string seen
	seenT float64
	cache map[string]string // tx hash -> sender, persisted so restarts skip mirror lookups
	cf    *os.File
}

// loadCache: tx hash -> sender lines ("hash from") from earlier runs.
func (p *pool) loadCache(path string) int {
	p.cache = map[string]string{}
	if b, err := os.ReadFile(path); err == nil {
		for _, ln := range strings.Split(string(b), "\n") {
			if f := strings.Fields(ln); len(f) == 2 {
				p.cache[f[0]] = f[1]
			}
		}
	}
	p.cf, _ = os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0644)
	return len(p.cache)
}

func parseSwap(l map[string]any) *swap {
	data := strings.TrimPrefix(l["data"].(string), "0x")
	w := func(i int) *big.Int { b, _ := new(big.Int).SetString(data[i*64:(i+1)*64], 16); return b }
	s256 := func(b *big.Int) float64 {
		if b.Bit(255) == 1 {
			b = new(big.Int).Sub(b, new(big.Int).Lsh(big.NewInt(1), 256))
		}
		f, _ := new(big.Float).SetInt(b).Float64()
		return f
	}
	sq, _ := new(big.Float).Quo(new(big.Float).SetInt(w(2)), new(big.Float).SetInt(new(big.Int).Lsh(big.NewInt(1), 96))).Float64()
	L, _ := new(big.Float).SetInt(w(3)).Float64()
	ts := l["timestamp"].(string)
	c, _ := strconv.ParseFloat(ts, 64)
	return &swap{Cons: c, ConsStr: ts, U: s256(w(0)), H: s256(w(1)), S: sq, L: L, TxHash: l["transaction_hash"].(string)}
}

func eid(a string) string { // same as analyze.eid
	a = strings.ToLower(strings.TrimPrefix(a, "0x"))
	if len(a) >= 24 && a[:24] == strings.Repeat("0", 24) {
		v, _ := new(big.Int).SetString(a, 16)
		return "0.0." + v.String()
	}
	if len(a) > 10 {
		a = a[:10]
	}
	return "0x" + a
}

func (p *pool) fetch(fromTs string, toTs float64) []*swap {
	u := fmt.Sprintf("%s/api/v1/contracts/%s/results/logs?topic0=%s&timestamp=gt:%s&timestamp=lte:%.0f&limit=100&order=asc", mirror, poolID, topicSw, fromTs, toTs)
	var out []*swap
	for u != "" {
		var d struct {
			Logs  []map[string]any       `json:"logs"`
			Links struct{ Next *string } `json:"links"`
		}
		if err := getJSON(u, &d); err != nil {
			emit("mirror_err", map[string]any{"err": err.Error()}, "mirror logs: "+err.Error())
			return out
		}
		for _, l := range d.Logs {
			out = append(out, parseSwap(l))
		}
		u = ""
		if d.Links.Next != nil && len(d.Logs) > 0 {
			u = mirror + *d.Links.Next
		}
	}
	return out
}

func (p *pool) resolveFrom(s *swap) {
	p.mu.Lock()
	if f, ok := p.cache[s.TxHash]; ok {
		s.From, s.fromDone = f, true
		p.mu.Unlock()
		return
	}
	p.mu.Unlock()
	var d struct {
		From string `json:"from"`
	}
	if err := getJSON(mirror+"/api/v1/contracts/results/"+s.TxHash, &d); err == nil {
		p.mu.Lock()
		s.From, s.fromDone = eid(d.From), true
		if p.cache != nil {
			p.cache[s.TxHash] = s.From
			if p.cf != nil {
				fmt.Fprintf(p.cf, "%s %s\n", s.TxHash, s.From)
			}
		}
		p.mu.Unlock()
	}
}

func (p *pool) add(sw []*swap) {
	p.mu.Lock()
	for _, s := range sw {
		if s.ConsStr > p.last || len(p.tape) == 0 {
			p.tape = append(p.tape, s)
			p.last = s.ConsStr
		}
	}
	p.seenT = float64(time.Now().UnixNano()) / 1e9
	p.mu.Unlock()
	sem := make(chan struct{}, 24) // the Tokyo mirror cluster answers in 1-8 s per lookup: bootstrap is latency-bound
	var wg sync.WaitGroup
	for _, s := range sw {
		wg.Add(1)
		sem <- struct{}{}
		go func(s *swap) { defer wg.Done(); p.resolveFrom(s); <-sem }(s)
	}
	wg.Wait()
}

func (p *pool) state() (s, L, cons float64, ok bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.tape) == 0 {
		return 0, 0, 0, false
	}
	t := p.tape[len(p.tape)-1]
	return t.S, t.L, t.Cons, true
}

func (p *pool) pollLoop() {
	for {
		p.mu.Lock()
		last := p.last
		p.mu.Unlock()
		if sw := p.fetch(last, float64(time.Now().Unix()+60)); len(sw) > 0 {
			p.add(sw)
		}
		time.Sleep(300 * time.Millisecond)
	}
}

// ---------- premium (lp1.premium_fn) ----------
type premium struct {
	mu   sync.Mutex
	last float64
	nb   int
	ns   int
}

func wmed(x, w []float64) float64 {
	idx := make([]int, len(x))
	for i := range idx {
		idx[i] = i
	}
	sort.Slice(idx, func(a, b int) bool { return x[idx[a]] < x[idx[b]] })
	tot := 0.0
	for _, v := range w {
		tot += v
	}
	c := 0.0
	for _, i := range idx {
		c += w[i]
		if c >= 0.5*tot {
			return x[i]
		}
	}
	return x[idx[len(idx)-1]]
}

func (pr *premium) update(p *pool, f *feed, arbers map[string]bool, now float64) {
	p.mu.Lock()
	tape := append([]*swap(nil), p.tape...)
	p.mu.Unlock()
	var xb, wb, xs, ws []float64
	for k := 1; k < len(tape); k++ {
		s := tape[k]
		if s.Cons > now-*obs || s.Cons < now-*obs-5**tau || !s.fromDone || !arbers[s.From] {
			continue
		}
		post := 100 / (s.S * s.S)
		pre := 100 / (tape[k-1].S * tape[k-1].S)
		d := -1.0
		if s.H < 0 {
			d = 1
		}
		R0 := f.at(s.Cons)
		R := f.at(s.Cons - 0.25)
		if math.IsNaN(R) || math.IsNaN(R0) || d*(pre/R0-1)*1e4 >= -15 {
			continue
		}
		w := math.Sqrt(math.Abs(s.U)/1e6) * math.Exp(-(now-s.Cons)/(*tau))
		if d > 0 {
			xb, wb = append(xb, math.Log(post/R)), append(wb, w)
		} else {
			xs, ws = append(xs, math.Log(post/R)), append(ws, w)
		}
	}
	pr.mu.Lock()
	pr.nb, pr.ns = len(xb), len(xs)
	if len(xb) >= 3 && len(xs) >= 3 {
		pr.last = 0.5 * (wmed(xb, wb) + wmed(xs, ws))
	}
	pr.mu.Unlock()
}

func (pr *premium) get() float64 { pr.mu.Lock(); defer pr.mu.Unlock(); return pr.last }

// ---------- calldata ----------
func evmLongZero(id string) []byte { // 0.0.N -> 20-byte long-zero address
	p := strings.Split(id, ".")
	n, _ := strconv.ParseUint(p[2], 10, 64)
	b := make([]byte, 20)
	for i := 0; i < 8; i++ {
		b[19-i] = byte(n >> (8 * i))
	}
	return b
}

func word(b []byte) []byte      { w := make([]byte, 32); copy(w[32-len(b):], b); return w }
func wordInt(v *big.Int) []byte { return word(v.Bytes()) }

// exactInputSingle((tokenIn, tokenOut, fee, recipient, deadline, amountIn, amountOutMinimum, sqrtPriceLimitX96)) selector 0x414bf389
func exactInputSingle(tokenIn, tokenOut string, recipient []byte, deadline int64, amountIn, outMin, sqrtLimit *big.Int) []byte {
	sel, _ := hex.DecodeString("414bf389")
	var b bytes.Buffer
	b.Write(sel)
	b.Write(word(evmLongZero(tokenIn)))
	b.Write(word(evmLongZero(tokenOut)))
	b.Write(wordInt(big.NewInt(feeTier)))
	b.Write(word(recipient))
	b.Write(wordInt(big.NewInt(deadline)))
	b.Write(wordInt(amountIn))
	b.Write(wordInt(outMin))
	b.Write(wordInt(sqrtLimit))
	return b.Bytes()
}

// multicall(bytes[]) calldata
func multicall(calls [][]byte) []byte {
	sel, _ := hex.DecodeString("ac9650d8")
	var head, tail bytes.Buffer
	off := 32 * len(calls)
	for _, c := range calls {
		head.Write(wordInt(big.NewInt(int64(off))))
		tail.Write(wordInt(big.NewInt(int64(len(c)))))
		pad := (32 - len(c)%32) % 32
		tail.Write(c)
		tail.Write(make([]byte, pad))
		off += 32 + len(c) + pad
	}
	var b bytes.Buffer
	b.Write(sel)
	b.Write(wordInt(big.NewInt(32)))
	b.Write(wordInt(big.NewInt(int64(len(calls)))))
	b.Write(head.Bytes())
	b.Write(tail.Bytes())
	return b.Bytes()
}

func sqrtLimitX96(price float64) *big.Int { // pool s = sqrt(100 / price), X96
	s := math.Sqrt(100 / price)
	bf := new(big.Float).Mul(big.NewFloat(s), new(big.Float).SetInt(new(big.Int).Lsh(big.NewInt(1), 96)))
	v, _ := bf.Int(nil)
	return v
}

// ---------- bot ----------
type bot struct {
	f        *feed
	p        *pool
	pr       *premium
	arbers   map[string]bool
	live     bool
	client   *hiero.Client
	acct     hiero.AccountID
	key      hiero.PrivateKey
	mu       sync.Mutex
	usdc     float64 // raw 1e6
	hb       float64 // raw 1e8 (WHBAR)
	hb0      float64
	inflight int     // sends not yet resolved (receipt arrives ~1.7 s after consensus, so sends are not serialized)
	resU     float64 // USDC raw reserved as input of in-flight buys
	resH     float64 // WHBAR raw reserved as input of in-flight sells
	resBuy   float64 // HBAR an in-flight buy could still add to inventory (planned)
	resSell  float64 // HBAR an in-flight sell could still remove
	selfS    float64 // pool s right after our last landed take (live) or planned (shadow)
	selfT    float64
	fees     float64 // $ paid
	pnl0     float64 // start value at fair
	stopped  string
	nDec     int
	recip    []byte
	sendIDs  []hiero.AccountID // send nodes in preference order (-nodes) // our account's canonical EVM address (the alias for ECDSA-alias accounts: the long-zero form reverts 282 INVALID_ALIAS_KEY)
}

// revertReason: Hedera puts the revert data hex in ErrorMessage; decode Error(string), else return the raw text.
func revertReason(m string) string {
	h := strings.TrimPrefix(m, "0x")
	if strings.HasPrefix(h, "08c379a0") && len(h) >= 8+128 {
		if b, err := hex.DecodeString(h[8+128:]); err == nil {
			return strings.TrimRight(string(b), "\x00")
		}
	}
	return m
}

// warm: free COST_ANSWER queries to each send node every -warm s. Nodes close a connection after ~10 s without an RPC (GOAWAY,
// measured 12-05 from Tokyo); a reconnect costs TCP+TLS+request ~4 RTT (839-1061 ms Tokyo vs 214 ms warm). HTTP/2 pings do not count.
func (b *bot) warm(ids []hiero.AccountID) {
	pid, _ := hiero.ContractIDFromString(poolID)
	for {
		for _, id := range ids {
			t := time.Now()
			_, err := hiero.NewContractCallQuery().SetContractID(pid).SetGas(30000).SetFunction("slot0", nil).
				SetNodeAccountIDs([]hiero.AccountID{id}).GetCost(b.client)
			emit("warm", map[string]any{"node": id.String(), "rtt_ms": float64(time.Since(t).Microseconds()) / 1e3, "err": fmt.Sprint(err)}, "")
		}
		time.Sleep(time.Duration(*warmS * float64(time.Second)))
	}
}

// evmAddr: the account's canonical EVM address from the mirror node (its alias if it has one, else the long-zero form).
func evmAddr(acct string) []byte {
	var a struct {
		Evm string `json:"evm_address"`
	}
	if err := getJSON(mirror+"/api/v1/accounts/"+acct, &a); err != nil || len(a.Evm) != 42 {
		panic(fmt.Sprintf("evm_address for %s: %v %q", acct, err, a.Evm))
	}
	b, _ := hex.DecodeString(a.Evm[2:])
	return b
}

// ethCall: free mirror simulation of router calldata from our EVM address; returns the raw result or the error body.
func ethCall(from, cd []byte) (bool, string) {
	body, _ := json.Marshal(map[string]any{"from": "0x" + hex.EncodeToString(from), "to": "0x" + hex.EncodeToString(evmLongZero(routerID)),
		"data": "0x" + hex.EncodeToString(cd), "estimate": false, "gas": *gasLimit, "block": "latest"})
	r, err := hc.Post(mirror+"/api/v1/contracts/call", "application/json", bytes.NewReader(body))
	if err != nil {
		return false, err.Error()
	}
	defer r.Body.Close()
	var out map[string]any
	json.NewDecoder(r.Body).Decode(&out)
	return r.StatusCode == 200, fmt.Sprint(out)
}

func (b *bot) inv() float64 { return (b.hb - b.hb0) / 1e8 }

func (b *bot) onMid(m midPt, recv float64) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.inflight >= *maxFly || b.stopped != "" {
		return
	}
	t0 := time.Now()
	s, L, cons, ok := b.p.state()
	if !ok {
		return
	}
	seenAge := float64(time.Now().UnixNano())/1e9 - cons
	src := "mirror"
	if b.selfT > cons { // our own landed swap is newer than anything the mirror has shown
		s, src = b.selfS, "self"
	}
	prem := b.pr.get()
	fv := m.Mid * math.Exp(prem)
	P := 100 / (s * s)
	m6 := *mTakeBp / 1e4
	inv := b.inv()
	for _, dr := range []int{1, -1} {
		var Pt float64
		if dr > 0 {
			Pt = fv * (1 - m6) * (1 - F)
			if !(P < Pt) {
				continue
			}
		} else {
			Pt = fv * (1 + m6) / (1 - F)
			if !(P > Pt) {
				continue
			}
		}
		s1 := math.Sqrt(100 / Pt)
		var du, dh, plan float64        // $ for us, HBAR for us, planned raw input
		room := *capHB - inv - b.resBuy // in-flight takes count as filled for the cap
		if dr < 0 {
			room = *capHB + inv - b.resSell
		}
		if dr > 0 { // buy HBAR: USDC in, s falls to s1
			dh = L * (s - s1) / 1e8
			du = -L * (1/s1 - 1/s) / (1 - F) / 1e6
		} else {
			dh = -L * (s1 - s) / (1 - F) / 1e8
			du = L * (1/s - 1/s1) / 1e6
		}
		val := du + dh*fv - gasSwap
		rec := map[string]any{"t_ex": m.T, "t_recv": recv, "R": m.Mid, "prem_bp": prem * 1e4, "fair": fv, "P_seen": P, "seen_src": src,
			"seen_age_s": seenAge, "dir": dr, "Pt": Pt, "dev_bp": (P/fv - 1) * 1e4, "val_full": val, "inv": inv, "room": room}
		if room <= 1 {
			rec["action"] = "blocked_cap"
			emit("decision", rec, fmt.Sprintf("dir %+d dev %+.1f bp vs fair, BLOCKED by cap (inv %+.0f HBAR)", dr, (P/fv-1)*1e4, inv))
			return
		}
		if val <= minPi {
			return
		}
		if dr > 0 { // clip: HBAR out <= room, USDC in <= balance
			s1c := s1
			if dh > room {
				s1c = s - room*1e8/L
			}
			plan = math.Min(L*(1/s1c-1/s)/(1-F), b.usdc-b.resU)
		} else {
			plan = math.Min(math.Min(L*(s1-s)/(1-F), room*1e8), b.hb-b.resH)
		}
		if plan <= 0 {
			return
		}
		// exact value of the CLIPPED size on the pool curve (single range): input plan moves s to sc
		var valClip float64
		if dr > 0 { // USDC raw in -> 1/sc = 1/s + plan(1-F)/L ; HBAR out = L(s - sc)/1e8
			sc := 1 / (1/s + plan*(1-F)/L)
			valClip = L*(s-sc)/1e8*fv - plan/1e6 - gasSwap
		} else { // WHBAR raw in -> sc = s + plan(1-F)/L ; USDC out = L(1/s - 1/sc)/1e6
			sc := s + plan*(1-F)/L
			valClip = L*(1/s-1/sc)/1e6 - plan/1e8*fv - gasSwap
		}
		rec["val_clip"] = valClip
		if valClip <= minPi {
			return
		}
		b.nDec++
		rec["action"] = "take"
		rec["plan_in_raw"] = plan
		rec["decide_us"] = time.Since(t0).Microseconds()
		rec["mode"] = *mode
		emit("decision", rec, fmt.Sprintf("TAKE dir %+d: pool %.5f vs fair %.5f (%+.1f bp, prem %+.1f, seen %s %.1fs old) limit %.5f plan %.2f %s, est val $%.3f (full size $%.3f)",
			dr, P, fv, (P/fv-1)*1e4, prem*1e4, src, seenAge, Pt, plan/map[bool]float64{true: 1e6, false: 1e8}[dr > 0], map[bool]string{true: "USDC", false: "HBAR"}[dr > 0], valClip, val))
		if b.live {
			// reserve the input and the planned inventory change until this send resolves
			var dhPlan float64
			if dr > 0 {
				dhPlan = plan / 1e6 * (1 - F) / Pt
				b.resU += plan
				b.resBuy += dhPlan
			} else {
				dhPlan = plan / 1e8
				b.resH += plan
				b.resSell += dhPlan
			}
			b.inflight++
			// whether it fills (pool ends at our limit) or reverts SPL (pool already past it), the pool is at/through Pt now
			b.selfS, b.selfT = s1, float64(time.Now().UnixNano())/1e9
			if sendHook != nil { // offline test
				sendHook(dr, Pt, plan, dhPlan)
			} else {
				go b.send(dr, Pt, plan, dhPlan, fv, m)
			}
		} else { // paper: assume the planned fill at the limit price (optimistic); the offline checker scores it against the chain
			if dr > 0 {
				b.usdc -= plan
				b.hb += plan * (1 - F) / Pt * 100 // USDC raw 1e6 -> HBAR raw 1e8
			} else {
				b.hb -= plan
				b.usdc += plan * (1 - F) * Pt / 100
			}
			b.selfS, b.selfT = s1, float64(time.Now().UnixNano())/1e9
		}
		return
	}
}

var sendHook func(dr int, Pt, plan, dhPlan float64) // nil in production

// release: drop one resolved send's reservation
func (b *bot) release(dr int, plan, dhPlan float64) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.inflight--
	if dr > 0 {
		b.resU -= plan
		b.resBuy -= dhPlan
	} else {
		b.resH -= plan
		b.resSell -= dhPlan
	}
}

func (b *bot) send(dr int, Pt, plan, dhPlan, fv float64, m midPt) {
	defer b.release(dr, plan, dhPlan)
	tokIn, tokOut := usdcID, whbarID
	if dr < 0 {
		tokIn, tokOut = whbarID, usdcID
	}
	tB0 := time.Now()
	amt, _ := big.NewFloat(math.Floor(plan)).Int(nil)
	cd := exactInputSingle(tokIn, tokOut, b.recip, time.Now().Unix()+120, amt, big.NewInt(0), sqrtLimitX96(Pt))
	rid, _ := hiero.ContractIDFromString(routerID)
	tx, err := hiero.NewContractExecuteTransaction().SetContractID(rid).SetGas(*gasLimit).SetFunctionParameters(cd).SetNodeAccountIDs(b.sendIDs).
		SetMaxTransactionFee(hiero.HbarFrom(3, hiero.HbarUnits.Hbar)).FreezeWith(b.client)
	if err != nil {
		emit("send_err", map[string]any{"err": err.Error()}, "freeze: "+err.Error())
		return
	}
	tB1 := time.Now()
	tx = tx.Sign(b.key)
	tB2 := time.Now()
	tSend := time.Now().UnixNano()
	resp, err := tx.Execute(b.client)
	tPre := time.Now().UnixNano()
	rec := map[string]any{"dir": dr, "Pt": Pt, "plan_in_raw": plan, "fair": fv, "t_ex": m.T, "send_ns": tSend, "precheck_ns": tPre,
		"build_us": tB1.Sub(tB0).Microseconds(), "sign_us": tB2.Sub(tB1).Microseconds()}
	if err != nil {
		rec["err"] = err.Error()
		emit("send_err", rec, "execute: "+err.Error())
		return
	}
	rec["txid"] = resp.TransactionID.String()
	rec["node"] = resp.NodeID.String()
	rcpt, rerr := resp.SetValidateStatus(false).GetReceipt(b.client)
	rec["receipt_ns"] = time.Now().UnixNano()
	if rerr == nil {
		rec["status"] = rcpt.Status.String()
	}
	// token legs of a router swap are CHILD records (nonce 1, 3, ...); the parent holds only the fee
	r, err := resp.GetRecordQueryWithClient(b.client).SetIncludeChildren(true).SetValidateStatus(false).Execute(b.client)
	if err != nil {
		rec["err"] = "record: " + err.Error()
		emit("sent", rec, fmt.Sprintf("tx %s status %v (record err %v)", rec["txid"], rec["status"], err))
		return
	}
	rec["cons_ns"] = r.ConsensusTimestamp.UnixNano()
	rec["fee_hbar"] = r.TransactionFee.As(hiero.HbarUnits.Hbar)
	rec["t_ex_to_cons_ms"] = float64(r.ConsensusTimestamp.UnixNano())/1e6 - m.T*1000
	rec["send_to_cons_ms"] = float64(r.ConsensusTimestamp.UnixNano()-tSend) / 1e6
	var dU, dH int64
	recs := append([]hiero.TransactionRecord{r}, r.Children...)
	for _, rr := range recs {
		for tok, m := range rr.TokenTransfers {
			for _, tr := range m {
				if tr.AccountID.String() == b.acct.String() {
					if tok.String() == usdcID {
						dU += tr.Amount
					} else if tok.String() == whbarID {
						dH += tr.Amount
					}
				}
			}
		}
	}
	rec["n_child"] = len(r.Children)
	rec["d_usdc_raw"], rec["d_whbar_raw"] = dU, dH
	reason := ""
	if r.CallResult != nil {
		reason = revertReason(r.CallResult.ErrorMessage)
	}
	rec["revert"] = reason
	consT := float64(r.ConsensusTimestamp.UnixNano()) / 1e9
	hbarUSD := fv
	fee := r.TransactionFee.As(hiero.HbarUnits.Hbar) * hbarUSD
	b.mu.Lock()
	b.usdc += float64(dU)
	b.hb += float64(dH)
	b.fees += fee
	if dU != 0 || dH != 0 {
		val := float64(dU)/1e6 + float64(dH)/1e8*fv
		rec["fill_val_vs_fair"] = val
		rec["fill_px"] = math.Abs(float64(dU) / 1e6 / (float64(dH) / 1e8))
		// our post-swap pool state: the swap stopped at the limit or used the whole input; either way the mirror catches up in ~5 s
		b.selfS, b.selfT = math.Sqrt(100/Pt), consT
	} else if r.Receipt.Status != hiero.StatusSuccess {
		if reason == "SPL" { // price-limit revert: the true pool was already at/through our limit at consT -> use that, not the stale mirror view
			b.selfS, b.selfT = math.Sqrt(100/Pt), consT
		} else { // any other failure is a bug or a broken precondition (e.g. allowance): stop sending at once
			b.stopped = fmt.Sprintf("unexpected failure %v %q on %s", r.Receipt.Status, reason, rec["txid"])
		}
	}
	b.mu.Unlock()
	emit("sent", rec, fmt.Sprintf("tx %s %v %s node %s: print->cons %.0f ms, send->cons %.0f ms, build %d us sign %d us, dUSDC %+.2f dHBAR %+.1f fee %.4f HBAR %s",
		rec["txid"], rec["status"], reason, rec["node"], rec["t_ex_to_cons_ms"], rec["send_to_cons_ms"], rec["build_us"], rec["sign_us"], float64(dU)/1e6, float64(dH)/1e8, rec["fee_hbar"], b.stopped))
}

func (b *bot) heartbeat() {
	for range time.Tick(60 * time.Second) {
		b.f.mu.Lock()
		cur := b.f.cur
		u := b.f.usdt
		b.f.mu.Unlock()
		s, _, cons, _ := b.p.state()
		prem := b.pr.get()
		fv := cur.Mid * math.Exp(prem)
		b.mu.Lock()
		val := b.usdc/1e6 + b.hb/1e8*fv
		if b.pnl0 == 0 && fv > 0 {
			b.pnl0 = val
		}
		pnl := val - b.pnl0 - b.fees
		if b.live && b.stopped == "" {
			if pnl < -*stopUSD {
				b.stopped = fmt.Sprintf("stop: P&L %.2f < -%.0f", pnl, *stopUSD)
			} else if *feeCap > 0 && b.fees > *feeCap {
				b.stopped = fmt.Sprintf("fee cap: %.2f > %.0f", b.fees, *feeCap)
			} else if _, err := os.Stat(os.Getenv("HOME") + "/harb.stop"); err == nil {
				b.stopped = "kill file ~/harb.stop"
			}
		}
		rec := map[string]any{"R": cur.Mid, "usdt": u, "prem_bp": prem * 1e4, "nb": b.pr.nb, "ns": b.pr.ns, "fair": fv, "pool": 100 / (s * s),
			"pool_age_s": float64(time.Now().UnixNano())/1e9 - cons, "inv": b.inv(), "usdc": b.usdc / 1e6, "hbar": b.hb / 1e8,
			"pnl_vs_start_at_fair": pnl, "fees": b.fees, "takes": b.nDec, "stopped": b.stopped, "mode": *mode}
		b.mu.Unlock()
		emit("heartbeat", rec, fmt.Sprintf("Binance %.5f prem %+.1f bp (%d/%d) fair %.5f pool %.5f (%+.1f bp, %.1fs old) inv %+.0f takes %d pnl $%+.2f fees $%.2f %s",
			cur.Mid, prem*1e4, b.pr.nb, b.pr.ns, fv, 100/(s*s), (100/(s*s)/fv-1)*1e4, rec["pool_age_s"], b.inv(), b.nDec, pnl, b.fees, b.stopped))
		if b.live { // reconcile the bot's token book against the chain (mirror ~5 s behind; a take in the last ~10 s shows as a transient diff)
			hh, mu, mw, err := mirrorBalanceErr(*acctStr)
			if err != nil { // a mirror hiccup must not kill the bot (this used to panic: exit code 2)
				emit("mirror_err", map[string]any{"err": err.Error()}, "recon balance: "+err.Error())
				continue
			}
			b.mu.Lock()
			du, dw := (b.usdc-mu)/1e6, (b.hb-mw)/1e8
			b.mu.Unlock()
			emit("recon", map[string]any{"bot_minus_chain_usdc": du, "bot_minus_chain_whbar": dw, "chain_usdc": mu / 1e6, "chain_whbar": mw / 1e8, "chain_hbar": hh},
				fmt.Sprintf("bot - chain: USDC %+.6f WHBAR %+.8f (gas HBAR %.2f)", du, dw, hh))
		}
	}
}

func run() {
	var err error
	logF, err = os.OpenFile(*outPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0644)
	if err != nil {
		panic(err)
	}
	var arbL []string
	ab, err := os.ReadFile(*arbFile)
	if err != nil {
		panic(err)
	}
	json.Unmarshal(ab, &arbL)
	arbers := map[string]bool{}
	for _, a := range arbL {
		arbers[a] = true
	}
	b := &bot{f: &feed{}, p: &pool{}, pr: &premium{}, arbers: arbers, live: *mode == "live"}
	if b.live && os.Getenv("HARB_LIVE") != "1" {
		fmt.Println("live mode needs HARB_LIVE=1 in the environment")
		os.Exit(2)
	}
	// USDT-USD first, then Binance + swap history for the premium window
	go b.f.usdtLoop()
	for i := 0; i < 50 && b.f.usdt == 0; i++ {
		time.Sleep(100 * time.Millisecond)
	}
	win := 5**tau + *obs + 60
	nb := b.f.bootstrap(win)
	now := float64(time.Now().Unix())
	nc := b.p.loadCache(*cacheF)
	tb := time.Now()
	sw := b.p.fetch(fmt.Sprintf("%.0f", now-win), now+60)
	fmt.Printf("bootstrap: %d swaps, %d senders cached from earlier runs, fetching the rest...\n", len(sw), nc)
	b.p.add(sw)
	fmt.Printf("bootstrap senders resolved in %.1f s\n", time.Since(tb).Seconds())
	b.pr.update(b.p, b.f, arbers, float64(time.Now().UnixNano())/1e9)
	emit("start", map[string]any{"mode": *mode, "m_bp": *mTakeBp, "cap": *capHB, "binance_boot": nb, "swaps_boot": len(sw), "arbers": len(arbers),
		"prem_bp": b.pr.get() * 1e4, "usdt": b.f.usdt},
		fmt.Sprintf("mode %s m %.1f bp cap %.0f: bootstrapped %d Binance trades, %d pool swaps (%.1f h); premium %+.2f bp (%d buys/%d sells); USDT %.5f",
			*mode, *mTakeBp, *capHB, nb, len(sw), win/3600, b.pr.get()*1e4, b.pr.nb, b.pr.ns, b.f.usdt))
	if b.live {
		b.acct, _ = hiero.AccountIDFromString(*acctStr)
		kb, err := os.ReadFile(*keyFile)
		if err != nil {
			panic(err)
		}
		b.key, err = parseKey(string(kb))
		if err != nil {
			panic(err)
		}
		b.client = hiero.ClientForMainnet()
		b.client.SetOperator(b.acct, b.key)
		var ids []hiero.AccountID
		nm := map[string]string{}
		for _, n := range strings.Split(*nodesStr, ",") {
			id, _ := hiero.AccountIDFromString(n)
			ids = append(ids, id)
			nm[n] = n
		}
		_ = nm
		b.recip = evmAddr(*acctStr)
		hh, uu, ww := mirrorBalance(*acctStr)
		b.usdc, b.hb = uu, ww
		emit("balance", map[string]any{"hbar": hh, "usdc": b.usdc / 1e6, "whbar": b.hb / 1e8}, fmt.Sprintf("HBAR %.4f USDC %.2f WHBAR %.2f", hh, b.usdc/1e6, b.hb/1e8))
		b.client.SetNetwork(filterNetwork(b.client, ids))
		b.sendIDs = ids
		go b.warm(ids)
	} else {
		b.usdc, b.hb = *paperU*1e6, *paperH*1e8
	}
	b.hb0 = b.hb
	if *hb0Flag >= 0 {
		b.hb0 = *hb0Flag * 1e8
	}

	emit("baseline", map[string]any{"hb0": b.hb0 / 1e8, "inv": b.inv()}, fmt.Sprintf("cap baseline WHBAR %.2f, inv %+.2f HBAR", b.hb0/1e8, b.inv()))
	go b.p.pollLoop()
	go func() {
		for range time.Tick(5 * time.Second) {
			b.pr.update(b.p, b.f, arbers, float64(time.Now().UnixNano())/1e9)
		}
	}()
	go b.heartbeat()
	b.f.ws(b.onMid)
}

func filterNetwork(c *hiero.Client, ids []hiero.AccountID) map[string]hiero.AccountID {
	out := map[string]hiero.AccountID{}
	want := map[string]bool{}
	for _, id := range ids {
		want[id.String()] = true
	}
	for addr, id := range c.GetNetwork() {
		if want[id.String()] {
			out[addr] = id
		}
	}
	return out
}

// parseKey: "ed25519:<hex>", "ecdsa:<hex>" or DER (same as hlat)
func parseKey(s string) (hiero.PrivateKey, error) {
	s = strings.TrimPrefix(strings.TrimSpace(s), "0x")
	switch {
	case strings.HasPrefix(strings.ToLower(s), "ed25519:"):
		return hiero.PrivateKeyFromStringEd25519(strings.TrimPrefix(s[8:], "0x"))
	case strings.HasPrefix(strings.ToLower(s), "ecdsa:"):
		return hiero.PrivateKeyFromStringECDSA(strings.TrimPrefix(s[6:], "0x"))
	}
	return hiero.PrivateKeyFromStringDer(s)
}

// mirrorBalance: HBAR (whole), USDC raw, WHBAR raw via the mirror REST API (the SDK balance query is deprecated).
func mirrorBalance(acct string) (float64, float64, float64) {
	h, u, w, err := mirrorBalanceErr(acct)
	if err != nil {
		panic(err)
	}
	return h, u, w
}

func mirrorBalanceErr(acct string) (float64, float64, float64, error) {
	var a struct {
		Balance struct {
			Balance int64 `json:"balance"`
			Tokens  []struct {
				TokenID string `json:"token_id"`
				Balance int64  `json:"balance"`
			} `json:"tokens"`
		} `json:"balance"`
	}
	if err := getJSON(mirror+"/api/v1/accounts/"+acct, &a); err != nil {
		return 0, 0, 0, err
	}
	var u, w float64
	for _, t := range a.Balance.Tokens {
		if t.TokenID == usdcID {
			u = float64(t.Balance)
		} else if t.TokenID == whbarID {
			w = float64(t.Balance)
		}
	}
	return float64(a.Balance.Balance) / 1e8, u, w, nil
}

// ---------- one-time account setup (spends HBAR; run only with the user's OK) ----------
func clientFor() (*hiero.Client, hiero.AccountID, hiero.PrivateKey) {
	acct, err := hiero.AccountIDFromString(*acctStr)
	if err != nil {
		panic(err)
	}
	kb, err := os.ReadFile(*keyFile)
	if err != nil {
		panic(err)
	}
	key, err := parseKey(string(kb))
	if err != nil {
		panic(err)
	}
	c := hiero.ClientForMainnet()
	c.SetOperator(acct, key)
	c.SetDefaultMaxTransactionFee(hiero.HbarFrom(5, hiero.HbarUnits.Hbar)) // a 2-token allowance costs ~2 HBAR, above the SDK default
	return c, acct, key
}

func balance() { // free (mirror REST)
	h, u, w := mirrorBalance(*acctStr)
	fmt.Printf("%s: HBAR %.4f | USDC %.6f | WHBAR %.8f (mirror, ~5 s behind)\n", *acctStr, h, u/1e6, w/1e8)
}

func setupTx(what string, amt float64) {
	if os.Getenv("HARB_SETUP") != "1" {
		fmt.Println("setup spends HBAR: needs HARB_SETUP=1")
		os.Exit(2)
	}
	c, acct, key := clientFor()
	uid, _ := hiero.TokenIDFromString(usdcID)
	wid, _ := hiero.TokenIDFromString(whbarID)
	rid, _ := hiero.AccountIDFromString(routerID)
	var resp hiero.TransactionResponse
	var err error
	switch what {
	case "associate": // USDC + WHBAR
		tx, e := hiero.NewTokenAssociateTransaction().SetAccountID(acct).SetTokenIDs(uid, wid).FreezeWith(c)
		if e != nil {
			panic(e)
		}
		resp, err = tx.Sign(key).Execute(c)
	case "approve": // router may pull USDC and WHBAR (allowance = amt whole units each)
		tx, e := hiero.NewAccountAllowanceApproveTransaction().
			ApproveTokenAllowance(uid, acct, rid, int64(amt*1e6)).
			ApproveTokenAllowance(wid, acct, rid, int64(amt*1e8)).FreezeWith(c)
		if e != nil {
			panic(e)
		}
		resp, err = tx.Sign(key).Execute(c)
	case "wrap": // HBAR -> WHBAR via the WHBAR helper contract deposit()
		wc, _ := hiero.ContractIDFromString(whbarHelperID)
		sel, _ := hex.DecodeString("d0e30db0")
		tx, e := hiero.NewContractExecuteTransaction().SetContractID(wc).SetGas(100000).SetPayableAmount(hiero.HbarFrom(amt, hiero.HbarUnits.Hbar)).
			SetFunctionParameters(sel).FreezeWith(c)
		if e != nil {
			panic(e)
		}
		resp, err = tx.Sign(key).Execute(c)
	case "send": // native HBAR transfer of AMT to HARB_DEST (user-requested returns only)
		dest, e := hiero.AccountIDFromString(os.Getenv("HARB_DEST"))
		if e != nil || os.Getenv("HARB_DEST") == "" {
			fmt.Println("send needs HARB_DEST=0.0.x")
			os.Exit(2)
		}
		tx, e := hiero.NewTransferTransaction().
			AddHbarTransfer(acct, hiero.HbarFrom(-amt, hiero.HbarUnits.Hbar)).
			AddHbarTransfer(dest, hiero.HbarFrom(amt, hiero.HbarUnits.Hbar)).FreezeWith(c)
		if e != nil {
			panic(e)
		}
		fmt.Printf("sending %.8f HBAR %s -> %s\n", amt, acct, dest)
		resp, err = tx.Sign(key).Execute(c)
	case "gasbuy": // buy native HBAR (gas) with AMT USDC in ONE router multicall: exactInputSingle(USDC->WHBAR, recipient=router)
		// + unwrapWHBAR(min, us). The router pulls USDC only from msg.sender (us) via the existing router allowance and
		// unwraps its own WHBAR: no new allowance. Both minimums = AMT / Binance fair, so it fills at fair or better
		// (pool fee included) or reverts. A free mirror simulation must pass before anything is sent.
		var bk struct{ BidPrice, AskPrice string }
		var ut struct{ Price string }
		if err := getJSON("https://api.binance.com/api/v3/ticker/bookTicker?symbol=HBARUSDT", &bk); err != nil {
			fmt.Println("binance price unavailable:", err)
			os.Exit(2)
		}
		if err := getJSON("https://api.exchange.coinbase.com/products/USDT-USD/ticker", &ut); err != nil {
			fmt.Println("usdt price unavailable:", err)
			os.Exit(2)
		}
		bb, _ := strconv.ParseFloat(bk.BidPrice, 64)
		ba, _ := strconv.ParseFloat(bk.AskPrice, 64)
		u, _ := strconv.ParseFloat(ut.Price, 64)
		fair := (bb + ba) / 2 * u
		if !(fair > 0.01 && fair < 1) || amt <= 0 || amt > 50 {
			fmt.Printf("refusing: fair %.6f, amount %.2f USDC (allowed 0-50)\n", fair, amt)
			os.Exit(2)
		}
		inRaw := big.NewInt(int64(math.Round(amt * 1e6)))
		minOut := big.NewInt(int64(math.Floor(amt / fair * 1e8)))
		us := evmAddr(*acctStr)
		swap := exactInputSingle(usdcID, whbarID, evmLongZero(routerID), time.Now().Unix()+120, inRaw, minOut, big.NewInt(0))
		var uw bytes.Buffer
		sel, _ := hex.DecodeString("5fb043af") // unwrapWHBAR(uint256 amountMinimum, address recipient)
		uw.Write(sel)
		uw.Write(wordInt(minOut))
		uw.Write(word(us))
		cd := multicall([][]byte{swap, uw.Bytes()})
		fmt.Printf("gasbuy: %.2f USDC -> >= %.4f HBAR (fair %.6f USD/HBAR: Binance %s/%s x USDT %.5f), recipient 0x%x\n",
			amt, float64(minOut.Int64())/1e8, fair, bk.BidPrice, bk.AskPrice, u, us)
		if ok, res := ethCall(us, cd); !ok {
			fmt.Println("free simulation FAILED, nothing sent:", res)
			os.Exit(3)
		}
		if os.Getenv("GASBUY_DRY") == "1" {
			fmt.Println("free simulation OK; GASBUY_DRY=1, nothing sent")
			return
		}
		fmt.Println("free simulation OK; sending")
		rid2, _ := hiero.ContractIDFromString(routerID)
		tx, e := hiero.NewContractExecuteTransaction().SetContractID(rid2).SetGas(400000).SetFunctionParameters(cd).
			SetMaxTransactionFee(hiero.HbarFrom(3, hiero.HbarUnits.Hbar)).FreezeWith(c)
		if e != nil {
			panic(e)
		}
		resp, err = tx.Sign(key).Execute(c)
		if err == nil {
			r, rerr := resp.SetValidateStatus(false).GetRecord(c)
			if rerr == nil {
				fmt.Printf("gasbuy tx %s -> %v, fee %.4f HBAR\n", resp.TransactionID.String(), r.Receipt.Status, r.TransactionFee.As(hiero.HbarUnits.Hbar))
			}
		}
	case "swap": // one WHBAR -> USDC sell of AMT through the LIVE send path (bot.send), limit = last pool price - 30 bp
		logF, _ = os.OpenFile("setup_swap.jsonl", os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0644)
		p := &pool{}
		now := float64(time.Now().Unix())
		sw := p.fetch(fmt.Sprintf("%.0f", now-3600), now+60)
		if len(sw) == 0 {
			fmt.Println("no pool swaps in the last hour")
			os.Exit(2)
		}
		last := sw[len(sw)-1]
		P := 100 / (last.S * last.S)
		lim := 5.0 // bp below the last pool price: the swap stops there (partial fill) instead of paying more slippage
		if v, e := strconv.ParseFloat(os.Getenv("SWAP_BP"), 64); e == nil && v > 0 {
			lim = v
		}
		Pt := P * (1 - lim/1e4)
		// fair check: never sell into a pool that is already cheap vs Binance x Coinbase USDT
		var bk struct{ BidPrice, AskPrice string }
		var ut struct{ Price string }
		if err := getJSON("https://api.binance.com/api/v3/ticker/bookTicker?symbol=HBARUSDT", &bk); err != nil {
			fmt.Println("binance price unavailable:", err)
			os.Exit(2)
		}
		if err := getJSON("https://api.exchange.coinbase.com/products/USDT-USD/ticker", &ut); err != nil {
			fmt.Println("usdt price unavailable:", err)
			os.Exit(2)
		}
		bb, _ := strconv.ParseFloat(bk.BidPrice, 64)
		ba, _ := strconv.ParseFloat(bk.AskPrice, 64)
		u, _ := strconv.ParseFloat(ut.Price, 64)
		fair := (bb + ba) / 2 * u
		fmt.Printf("last pool swap %.1f s ago: price %.6f; Binance mid x USDT %.6f (pool %+.1f bp vs it); selling %.2f WHBAR, limit %.6f (-%.1f bp)\n",
			now-last.Cons, P, fair, (P/fair-1)*1e4, amt, Pt, lim)
		if P < fair*(1-lim/1e4) {
			fmt.Println("pool is cheap vs Binance: not selling now, retry later")
			os.Exit(3)
		}
		b := &bot{live: true, client: c, acct: acct, key: key, recip: evmAddr(acct.String())}
		for _, n := range strings.Split(*nodesStr, ",") { // same send nodes as the bot (send() pins them)
			id, _ := hiero.AccountIDFromString(n)
			b.sendIDs = append(b.sendIDs, id)
		}
		c.SetNetwork(filterNetwork(c, b.sendIDs))
		a, _ := big.NewFloat(math.Floor(amt * 1e8)).Int(nil)
		ok, res := ethCall(b.recip, exactInputSingle(whbarID, usdcID, b.recip, time.Now().Unix()+120, a, big.NewInt(0), sqrtLimitX96(Pt)))
		fmt.Printf("recipient 0x%x; free eth_call of the same calldata: ok=%v %s\n", b.recip, ok, res)
		if !ok {
			os.Exit(2)
		}
		b.inflight, b.resH, b.resSell = 1, math.Floor(amt*1e8), amt
		b.send(-1, Pt, math.Floor(amt*1e8), amt, P, midPt{T: float64(time.Now().UnixNano()) / 1e9, Mid: P})
		time.Sleep(6 * time.Second)
		balance()
		return
	default:
		fmt.Println("setup associate | approve AMT | gasbuy USDC_AMT | wrap HBAR_AMT | swap WHBAR_AMT")
		os.Exit(2)
	}
	if err != nil {
		panic(err)
	}
	r, err := resp.SetValidateStatus(false).GetReceipt(c)
	fmt.Printf("%s tx %s -> %v %v\n", what, resp.TransactionID, r.Status, err)
	balance()
}

// ---------- validation subcommands (free) ----------
func calldataTest() {
	// find recent arber exactInputSingle calls on the router, decode, re-encode, compare
	var d struct {
		Results []struct {
			FP   string `json:"function_parameters"`
			From string `json:"from"`
			TS   string `json:"timestamp"`
		} `json:"results"`
	}
	now := time.Now().Unix()
	u := fmt.Sprintf("%s/api/v1/contracts/%s/results?timestamp=gte:%d&timestamp=lte:%d&limit=100&order=desc", mirror, routerID, now-3600, now)
	if err := getJSON(u, &d); err != nil {
		panic(err)
	}
	n, okN := 0, 0
	for _, r := range d.Results {
		if !strings.HasPrefix(r.FP, "0x414bf389") || len(r.FP) != 2+8+8*64 {
			continue
		}
		raw, _ := hex.DecodeString(r.FP[2:])
		w := func(i int) []byte { return raw[4+32*i : 4+32*(i+1)] }
		id := func(x []byte) string { return fmt.Sprintf("0.0.%d", new(big.Int).SetBytes(x[12:]).Uint64()) }
		fee := new(big.Int).SetBytes(w(2)).Int64()
		if fee != feeTier {
			continue
		}
		re := exactInputSingle(id(w(0)), id(w(1)), w(3)[12:], new(big.Int).SetBytes(w(4)).Int64(), new(big.Int).SetBytes(w(5)), new(big.Int).SetBytes(w(6)), new(big.Int).SetBytes(w(7)))
		same := bytes.Equal(re, raw)
		n++
		if same {
			okN++
		}
		if n <= 3 {
			lim, _ := new(big.Float).Quo(new(big.Float).SetInt(new(big.Int).SetBytes(w(7))), new(big.Float).SetInt(new(big.Int).Lsh(big.NewInt(1), 96))).Float64()
			fmt.Printf("%s from %s: tokenIn %s tokenOut %s amountIn %s outMin %s limit price %.5f -> re-encoded identical: %v\n",
				r.TS, eid(r.From), id(w(0)), id(w(1)), new(big.Int).SetBytes(w(5)), new(big.Int).SetBytes(w(6)), func() float64 {
					if lim == 0 {
						return 0
					}
					return 100 / (lim * lim)
				}(), same)
		}
	}
	fmt.Printf("exactInputSingle 0.15%% calls in the last hour: %d, re-encoded byte-identical: %d\n", n, okN)
}

func simulate(from, dir string, amt string, limit float64) {
	tokIn, tokOut := usdcID, whbarID
	if dir == "sell" {
		tokIn, tokOut = whbarID, usdcID
	}
	a, _ := new(big.Int).SetString(amt, 10)
	fb, _ := hex.DecodeString(strings.TrimPrefix(from, "0x"))
	cd := exactInputSingle(tokIn, tokOut, fb, time.Now().Unix()+120, a, big.NewInt(0), sqrtLimitX96(limit))
	body, _ := json.Marshal(map[string]any{"from": from, "to": "0x" + hex.EncodeToString(evmLongZero(routerID)), "data": "0x" + hex.EncodeToString(cd), "estimate": false, "gas": 400000, "block": "latest"})
	r, err := hc.Post(mirror+"/api/v1/contracts/call", "application/json", bytes.NewReader(body))
	if err != nil {
		panic(err)
	}
	var out map[string]any
	json.NewDecoder(r.Body).Decode(&out)
	fmt.Printf("eth_call %s %s amountIn %s limit %.5f -> http %d %v\n", dir, from, amt, limit, r.StatusCode, out)
}

func main() {
	if len(os.Args) < 2 {
		fmt.Println("usage: harb run [flags] | harb calldata-test | harb simulate -from 0x.. -dir buy|sell -amt RAW -limit PRICE | harb balance | harb setup -what associate|approve|wrap -n AMT")
		os.Exit(2)
	}
	cmd := os.Args[1]
	os.Args = append([]string{os.Args[0]}, os.Args[2:]...)
	from := flag.String("from", "", "simulate: sender EVM address")
	dir := flag.String("dir", "buy", "simulate: buy|sell HBAR")
	amt := flag.String("amt", "1000000", "simulate: amountIn raw")
	lim := flag.Float64("limit", 0, "simulate: limit price USD/HBAR")
	what := flag.String("what", "", "setup: associate | approve | wrap")
	n := flag.Float64("n", 0, "setup: amount (approve: whole units per token; wrap: HBAR)")
	flag.Parse()
	switch cmd {
	case "run":
		run()
	case "calldata-test":
		calldataTest()
	case "simulate":
		simulate(*from, *dir, *amt, *lim)
	case "balance":
		balance()
	case "conncheck": // free: the bot's exact client config; per node 6 back-to-back cost queries, timed, plus the network map it uses
		c := hiero.ClientForMainnet()
		var ids []hiero.AccountID
		for _, n := range strings.Split(*nodesStr, ",") {
			id, _ := hiero.AccountIDFromString(n)
			ids = append(ids, id)
		}
		c.SetNetwork(filterNetwork(c, ids))
		for addr, id := range c.GetNetwork() {
			fmt.Printf("network entry %s -> %s\n", addr, id)
		}
		_, acct, key := clientFor()
		c.SetOperator(acct, key)
		pid, _ := hiero.ContractIDFromString(poolID)
		if gaps := os.Getenv("GAPS"); gaps != "" { // idle-gap test on the first node: does the connection survive idle time?
			id := ids[0]
			for _, g := range strings.Split(gaps, ",") {
				d, _ := time.ParseDuration(g)
				time.Sleep(d)
				t := time.Now()
				_, err := hiero.NewContractCallQuery().SetContractID(pid).SetGas(30000).SetFunction("slot0", nil).
					SetNodeAccountIDs([]hiero.AccountID{id}).GetCost(c)
				fmt.Printf("%s %s after idle %s: %.1f ms err %v\n", time.Now().UTC().Format("15:04:05.000"), id, g, float64(time.Since(t).Microseconds())/1e3, err)
			}
			return
		}
		for _, id := range ids {
			for k := 0; k < 6; k++ {
				t := time.Now()
				_, err := hiero.NewContractCallQuery().SetContractID(pid).SetGas(30000).SetFunction("slot0", nil).
					SetNodeAccountIDs([]hiero.AccountID{id}).GetCost(c)
				fmt.Printf("%s %s cost query %d: %.1f ms err %v\n", time.Now().UTC().Format("15:04:05.000"), id, k, float64(time.Since(t).Microseconds())/1e3, err)
			}
		}
	case "nodecost": // free: what a ContractCallLocal slot0() on the pool costs at each node (COST_ANSWER queries are free)
		c, _, _ := clientFor()
		pid, _ := hiero.ContractIDFromString(poolID)
		for _, n := range strings.Split(*nodesStr, ",") {
			nid, _ := hiero.AccountIDFromString(n)
			t := time.Now()
			cost, err := hiero.NewContractCallQuery().SetContractID(pid).SetGas(30000).SetFunction("slot0", nil).
				SetNodeAccountIDs([]hiero.AccountID{nid}).GetCost(c)
			fmt.Printf("node %s slot0 query cost %v (err %v) cost-query rtt %.1f ms\n", n, cost, err, float64(time.Since(t).Microseconds())/1e3)
		}
	case "setup": // harb setup -what associate|approve|wrap -n AMT
		setupTx(*what, *n)
	}
}
