package main

import (
	"encoding/json"
	"testing"
)

// Real payload shapes: ws @trade and REST aggTrades both carry "m" and the always-true "M".
func TestBinTradeSide(t *testing.T) {
	cases := []struct {
		raw     string
		wantM   bool
		wantT   int64
		comment string
	}{
		{`{"e":"trade","E":1796507252897,"s":"HBARUSDT","t":288660005,"p":"0.04847","q":"155","T":1796507252896,"m":false,"M":true}`, false, 1796507252896, "ws aggressive buy"},
		{`{"e":"trade","E":1796507252897,"s":"HBARUSDT","t":288660005,"p":"0.04847","q":"155","T":1796507252896,"m":true,"M":true}`, true, 1796507252896, "ws aggressive sell"},
		{`{"a":175623641,"p":"0.04847","q":"155","f":288660005,"l":288660005,"T":1796507252896,"m":false,"M":true}`, false, 1796507252896, "rest aggressive buy"},
		{`{"a":175623641,"p":"0.04847","q":"155","f":288660005,"l":288660005,"T":1796507252896,"m":true,"M":true}`, true, 1796507252896, "rest aggressive sell"},
		{`{"e":"trade","T":1796507252896,"t":288660005,"p":"0.04847","m":false,"M":true}`, false, 1796507252896, "t after T"},
	}
	for _, c := range cases {
		var tr binTrade
		if err := json.Unmarshal([]byte(c.raw), &tr); err != nil {
			t.Fatal(err)
		}
		if tr.M != c.wantM || tr.T != c.wantT || tr.P != "0.04847" {
			t.Errorf("%s: got m=%v T=%d p=%s, want m=%v T=%d", c.comment, tr.M, tr.T, tr.P, c.wantM, c.wantT)
		}
	}
}

// With both sides seen the feed mid is the average of the last aggressive buy and sell.
func TestFeedMidBothSides(t *testing.T) {
	f := &feed{usdt: 1}
	f.onTrade(100.0, 0.0485, true)
	p, _ := f.onTrade(100.1, 0.0484, false)
	if d := p.Mid - 0.04845; d > 1e-12 || d < -1e-12 {
		t.Errorf("mid %v, want 0.04845", p.Mid)
	}
}
