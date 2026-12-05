// hlat: Hedera submit -> consensus latency probe.
//
//	hlat keygen <keyfile>                       new ECDSA key (0600), prints EVM address to fund
//	hlat probe <keyfile> <account> <host> <rounds> <gap_ms> <out.jsonl>
//
// probe: per round, every mainnet consensus node (shuffled) gets one 1-tinybar CryptoTransfer
// (payer -> 0.0.98, fee ~$0.0001) sent only to that node over gRPC. Logged per tx: local send time,
// precheck return time, then (resolved from the mirror node ~8 s later) the consensus timestamp.
// Every line is printed as it happens; a per-node summary prints after every round.
package main

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"net"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	hiero "github.com/hiero-ledger/hiero-sdk-go/v2/sdk"
)

const mirror = "https://mainnet-public.mirrornode.hedera.com"

type node struct {
	ID, Desc, IP string
	Port         int
	RTTms        float64
}

type rec struct {
	Host      string  `json:"host"`
	Node      string  `json:"node"`
	Desc      string  `json:"desc"`
	TxID      string  `json:"txid"`
	SendNs    int64   `json:"send_ns"`
	PreNs     int64   `json:"precheck_ns"`
	Err       string  `json:"err,omitempty"`
	ConsNs    int64   `json:"cons_ns,omitempty"`
	Result    string  `json:"result,omitempty"`
	SendToCon float64 `json:"send_to_cons_ms,omitempty"`
	PreRTT    float64 `json:"precheck_ms"`
	TCPms     float64 `json:"tcp_ms"`
}

func getJSON(url string, v any) error {
	c := http.Client{Timeout: 20 * time.Second}
	r, err := c.Get(url)
	if err != nil {
		return err
	}
	defer r.Body.Close()
	if r.StatusCode != 200 {
		return fmt.Errorf("http %d", r.StatusCode)
	}
	return json.NewDecoder(r.Body).Decode(v)
}

func addressBook() []node {
	var out []node
	url := mirror + "/api/v1/network/nodes?limit=25"
	for url != "" {
		var d struct {
			Nodes []struct {
				Acct string `json:"node_account_id"`
				Desc string `json:"description"`
				EPs  []struct {
					IP   string `json:"ip_address_v4"`
					Dom  string `json:"domain_name"`
					Port int    `json:"port"`
				} `json:"service_endpoints"`
			} `json:"nodes"`
			Links struct{ Next *string } `json:"links"`
		}
		if err := getJSON(url, &d); err != nil {
			panic(err)
		}
		for _, n := range d.Nodes {
			for _, e := range n.EPs {
				h := e.IP
				if h == "" {
					h = e.Dom
				}
				if e.Port == 50211 && h != "" {
					out = append(out, node{ID: n.Acct, Desc: n.Desc, IP: h, Port: 50211})
					break
				}
			}
		}
		url = ""
		if d.Links.Next != nil {
			url = mirror + *d.Links.Next
		}
	}
	return out
}

func tcpRTT(addr string) float64 {
	best := 1e9
	for i := 0; i < 3; i++ {
		t := time.Now()
		c, err := net.DialTimeout("tcp", addr, 3*time.Second)
		if err != nil {
			continue
		}
		d := float64(time.Since(t).Microseconds()) / 1000
		c.Close()
		if d < best {
			best = d
		}
	}
	return best
}

func mirrorTxID(id hiero.TransactionID) string {
	vs := id.ValidStart
	return fmt.Sprintf("%s-%d-%09d", id.AccountID.String(), vs.Unix(), vs.Nanosecond())
}

func resolve(txid string) (int64, string, error) {
	var d struct {
		Txs []struct {
			Cons   string `json:"consensus_timestamp"`
			Result string `json:"result"`
			Node   string `json:"node"`
		} `json:"transactions"`
	}
	if err := getJSON(mirror+"/api/v1/transactions/"+txid, &d); err != nil {
		return 0, "", err
	}
	if len(d.Txs) == 0 {
		return 0, "", fmt.Errorf("none")
	}
	p := strings.SplitN(d.Txs[0].Cons, ".", 2)
	s, _ := strconv.ParseInt(p[0], 10, 64)
	ns, _ := strconv.ParseInt((p[1] + "000000000")[:9], 10, 64)
	return s*1e9 + ns, d.Txs[0].Result, nil
}

func main() {
	if len(os.Args) < 2 {
		fmt.Println("usage: hlat keygen <keyfile> | hlat probe <keyfile> <account> <host> <rounds> <gap_ms> <out.jsonl>")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "keygen":
		k, err := hiero.PrivateKeyGenerateEcdsa()
		if err != nil {
			panic(err)
		}
		if err := os.WriteFile(os.Args[2], []byte(k.StringDer()+"\n"), 0600); err != nil {
			panic(err)
		}
		fmt.Printf("key written to %s\npublic key %s\nEVM address 0x%s\n", os.Args[2], k.PublicKey().StringDer(), k.PublicKey().ToEvmAddress())
	case "probe":
		probe()
	case "whoami": // hlat whoami <keyfile>: key type + public key, to check the file before a run
		kb, err := os.ReadFile(os.Args[2])
		if err != nil {
			panic(err)
		}
		k, err := parseKey(string(kb))
		if err != nil {
			panic(err)
		}
		fmt.Printf("public key %s\n", k.PublicKey().StringDer())
	}
}

// parseKey: "ed25519:<hex>", "ecdsa:<hex>" (raw keys as HashPack exports them) or a DER-encoded key.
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

func probe() {
	kb, err := os.ReadFile(os.Args[2])
	if err != nil {
		panic(err)
	}
	key, err := parseKey(strings.TrimSpace(string(kb)))
	if err != nil {
		panic(err)
	}
	acct, err := hiero.AccountIDFromString(os.Args[3])
	if err != nil {
		panic(err)
	}
	host := os.Args[4]
	rounds, _ := strconv.Atoi(os.Args[5])
	gapMs, _ := strconv.Atoi(os.Args[6])
	out, err := os.OpenFile(os.Args[7], os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
	if err != nil {
		panic(err)
	}
	fee, _ := hiero.AccountIDFromString("0.0.98")

	nodes := addressBook()
	if f := os.Getenv("HLAT_NODES"); f != "" { // e.g. 0.0.7,0.0.4,0.0.36: probe only these
		want := map[string]bool{}
		for _, x := range strings.Split(f, ",") {
			want[strings.TrimSpace(x)] = true
		}
		var keep []node
		for _, n := range nodes {
			if want[n.ID] {
				keep = append(keep, n)
			}
		}
		nodes = keep
	}
	netmap := map[string]hiero.AccountID{}
	for i := range nodes {
		nodes[i].RTTms = tcpRTT(fmt.Sprintf("%s:%d", nodes[i].IP, nodes[i].Port))
		id, _ := hiero.AccountIDFromString(nodes[i].ID)
		netmap[fmt.Sprintf("%s:%d", nodes[i].IP, nodes[i].Port)] = id
		fmt.Printf("[%s] node %s %-45.45s %s tcp_connect %.1f ms\n", host, nodes[i].ID, nodes[i].Desc, nodes[i].IP, nodes[i].RTTms)
	}
	client := hiero.ClientForNetwork(netmap)
	client.SetOperator(acct, key)
	client.SetMaxAttempts(1)

	var mu sync.Mutex
	var all []*rec
	pending := make(chan *rec, 100000)
	var wg sync.WaitGroup
	wg.Add(1)
	go func() { // resolver: consensus timestamp from the mirror node, printed per tx as soon as known
		defer wg.Done()
		for r := range pending {
			if r.Err != "" {
				continue
			}
			wait := time.Until(time.Unix(0, r.SendNs).Add(8 * time.Second))
			if wait > 0 {
				time.Sleep(wait)
			}
			for try := 0; try < 10; try++ {
				c, res, err := resolve(r.TxID)
				if err == nil {
					mu.Lock()
					r.ConsNs, r.Result = c, res
					r.SendToCon = float64(c-r.SendNs) / 1e6
					b, _ := json.Marshal(r)
					out.Write(append(b, '\n'))
					mu.Unlock()
					fmt.Printf("[%s] %s %-28.28s send->consensus %8.1f ms  precheck %6.1f ms  %s\n", host, r.Node, r.Desc, r.SendToCon, r.PreRTT, res)
					break
				}
				time.Sleep(2 * time.Second)
			}
		}
	}()

	summary := func(label string) {
		mu.Lock()
		defer mu.Unlock()
		by := map[string][]float64{}
		desc := map[string]string{}
		for _, r := range all {
			if r.ConsNs > 0 && r.Result == "SUCCESS" {
				by[r.Node] = append(by[r.Node], r.SendToCon)
				desc[r.Node] = r.Desc
			}
		}
		type row struct {
			n          string
			med, mn, p90 float64
			k          int
		}
		var rows []row
		for n, v := range by {
			sort.Float64s(v)
			rows = append(rows, row{n, v[len(v)/2], v[0], v[int(0.9*float64(len(v)-1))], len(v)})
		}
		sort.Slice(rows, func(i, j int) bool { return rows[i].med < rows[j].med })
		fmt.Printf("[%s] ---- %s: send->consensus by node (best first) ----\n", host, label)
		for _, r := range rows {
			fmt.Printf("[%s]   %-8s %-40.40s n=%3d median %7.1f  min %7.1f  p90 %7.1f ms\n", host, r.n, desc[r.n], r.k, r.med, r.mn, r.p90)
		}
	}

	for rd := 0; rd < rounds; rd++ {
		order := rand.Perm(len(nodes))
		for _, i := range order {
			n := nodes[i]
			nid, _ := hiero.AccountIDFromString(n.ID)
			vs := time.Now().Add(-3 * time.Second)
			txid := hiero.NewTransactionIDWithValidStart(acct, vs)
			tx, err := hiero.NewTransferTransaction().
				AddHbarTransfer(acct, hiero.HbarFromTinybar(-1)).
				AddHbarTransfer(fee, hiero.HbarFromTinybar(1)).
				SetTransactionID(txid).
				SetNodeAccountIDs([]hiero.AccountID{nid}).
				FreezeWith(client)
			r := &rec{Host: host, Node: n.ID, Desc: n.Desc, TxID: mirrorTxID(txid), TCPms: n.RTTms}
			if err == nil {
				tx.Sign(key)
				t := time.Now()
				r.SendNs = t.UnixNano()
				_, err = tx.Execute(client)
				r.PreNs = time.Now().UnixNano()
				r.PreRTT = float64(r.PreNs-r.SendNs) / 1e6
			}
			if err != nil {
				r.Err = err.Error()
				fmt.Printf("[%s] %s send error: %v\n", host, n.ID, err)
			}
			mu.Lock()
			all = append(all, r)
			mu.Unlock()
			pending <- r
			time.Sleep(time.Duration(gapMs) * time.Millisecond)
		}
		fmt.Printf("[%s] round %d/%d sent\n", host, rd+1, rounds)
		if rd >= 1 {
			summary(fmt.Sprintf("after round %d (resolved so far)", rd+1))
		}
	}
	close(pending)
	wg.Wait()
	summary("FINAL")
}
