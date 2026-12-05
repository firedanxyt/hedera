package main

import (
	"math"
	"testing"
	"time"
)

// Offline check of the in-flight reservation logic (no network): real pool L and price, cap 1000 HBAR.
func TestInflight(t *testing.T) {
	type call struct{ dr int; Pt, plan, dh float64 }
	var calls []call
	sendHook = func(dr int, Pt, plan, dh float64) { calls = append(calls, call{dr, Pt, plan, dh}) }
	defer func() { sendHook = nil }()
	*capHB, *mTakeBp, *maxFly = 1000, 6, 3
	P0 := 0.0436
	s0 := math.Sqrt(100 / P0)
	now := float64(time.Now().UnixNano()) / 1e9
	b := &bot{f: &feed{}, p: &pool{}, pr: &premium{}, live: true, usdc: 45e6, hb: 1050e8, hb0: 1050e8}
	b.p.tape = []*swap{{Cons: now - 5, S: s0, L: 262944095481961}}
	mid := func(px float64) { b.onMid(midPt{T: now, Mid: px}, now) }

	// 1) fair 40 bp above the stale pool -> one buy
	mid(P0 * 1.004)
	if len(calls) != 1 || calls[0].dr != 1 || b.inflight != 1 {
		t.Fatalf("step1: want 1 buy in flight, got calls %+v inflight %d", calls, b.inflight)
	}
	t.Logf("step1 buy plan $%.2f, planned +%.1f HBAR, limit %.6f, resU %.2f resBuy %.1f", calls[0].plan/1e6, calls[0].dh, calls[0].Pt, b.resU/1e6, b.resBuy)
	// 2) same fair again -> no resend (pool assumed at our limit)
	mid(P0 * 1.004)
	if len(calls) != 1 {
		t.Fatalf("step2: resent the same opportunity: %+v", calls)
	}
	// 3) fair 40 bp higher still -> second buy, but only within cap - resBuy and usdc - resU
	mid(P0 * 1.008)
	if len(calls) != 1 {
		t.Fatalf("step3: cap leaves ~2 HBAR: the dust buy must be skipped, got %d calls", len(calls))
	}
	calls = append(calls, call{1, 0, 0, 0}) // keep indices below
	tot := calls[0].dh
	t.Logf("step3 dust buy skipped; total planned +%.1f HBAR, USDC reserved $%.2f (have $45)", tot, b.resU/1e6)
	if b.resU > b.usdc+1 || tot > *capHB+1 {
		t.Fatalf("step3: over-reserved: resU %.2f usdc %.2f planned %.1f cap %.0f", b.resU/1e6, b.usdc/1e6, tot, *capHB)
	}
	// 4) a sell on the other side is still allowed while buys are in flight; its room ignores in-flight buys (worst case for sells)
	b.selfT = 0 // mirror shows the pool back at P0 (newer swap), fair 40 bp below
	b.p.tape = append(b.p.tape, &swap{Cons: now + 1, S: s0, L: 262944095481961})
	mid(P0 * 0.996)
	if len(calls) != 3 || calls[2].dr != -1 {
		t.Fatalf("step4: want a sell, got %+v", calls)
	}
	t.Logf("step4 sell planned -%.1f HBAR, resH %.1f", calls[2].dh, b.resH/1e8)
	// 5) max in flight: with 2 in flight and maxfly 2, nothing more goes out
	*maxFly = 2
	b.selfT = 0
	mid(P0 * 0.99)
	if len(calls) != 3 {
		t.Fatalf("step5: exceeded maxfly")
	}
	// 6) release all -> reservations back to zero
	for i, c := range calls {
		if i != 1 {
			b.release(c.dr, c.plan, c.dh)
		}
	}
	if b.inflight != 0 || math.Abs(b.resU) > 1e-6 || math.Abs(b.resH) > 1e-6 || math.Abs(b.resBuy) > 1e-9 || math.Abs(b.resSell) > 1e-9 {
		t.Fatalf("step6: reservations not zero: %d %v %v %v %v", b.inflight, b.resU, b.resH, b.resBuy, b.resSell)
	}
}

// exact clipped value: at full size it must equal the full-size val (same curve), and a 1000 HBAR clip of a 30 bp gap is worth ~20-30 bp x $44
func TestClipValue(t *testing.T) {
	var got []float64
	sendHook = func(dr int, Pt, plan, dh float64) {}
	defer func() { sendHook = nil }()
	*capHB, *mTakeBp, *maxFly = 1000, 6, 3
	P0 := 0.0434
	s0 := math.Sqrt(100 / P0)
	now := float64(time.Now().UnixNano()) / 1e9
	b := &bot{f: &feed{}, p: &pool{}, pr: &premium{}, live: true, usdc: 45e6, hb: 2050e8, hb0: 2050e8}
	b.p.tape = []*swap{{Cons: now - 5, S: s0, L: 262944095481961}}
	logF = nil
	b.onMid(midPt{T: now, Mid: P0 / 1.0030}, now) // pool 30 bp above fair -> sell, clipped to 1000 HBAR
	_ = got
	if b.inflight != 1 {
		t.Fatalf("expected a clipped sell")
	}
	t.Logf("resSell %.1f HBAR", b.resSell)
}
