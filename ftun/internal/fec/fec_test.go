package fec

import (
	"bytes"
	"fmt"
	"math/rand"
	"testing"
	"time"

	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/proto"
)

// pipe wires an encoder to a decoder through a lossy, reordering, duplicating "network".
func run(t *testing.T, k, m, npkts int, loss float64, dup bool, seed int64) (got map[string]int, st Stats) {
	t.Helper()
	key := proto.NewKey("0123456789abcdef")
	rng := rand.New(rand.NewSource(seed))
	got = map[string]int{}
	dec := NewDecoder(func(p []byte) { got[string(p)]++ })
	var wire [][]byte
	enc := NewEncoder(k, m, time.Hour, 7, key, func(b []byte, _ bool) {
		wire = append(wire, append([]byte(nil), b...))
	})
	for i := 0; i < npkts; i++ {
		enc.Send([]byte(fmt.Sprintf("packet-%d-%s", i, bytes.Repeat([]byte{'x'}, rng.Intn(1300)))))
	}
	enc.mu.Lock()
	enc.flushLocked()
	enc.mu.Unlock()
	if dup {
		wire = append(wire, wire...)
	}
	rng.Shuffle(len(wire), func(i, j int) {
		if j-i < 8 && j-i > -8 { // local reordering
			wire[i], wire[j] = wire[j], wire[i]
		}
	})
	var sh proto.Shard
	for _, b := range wire {
		if rng.Float64() < loss {
			continue
		}
		body, err := key.Open(b)
		if err != nil {
			t.Fatal(err)
		}
		if err := proto.ParseShard(body, &sh); err != nil {
			t.Fatal(err)
		}
		dec.Push(&sh)
	}
	return got, dec.Stats()
}

func TestNoLossDeliversAllOnce(t *testing.T) {
	// with reordering, parity may arrive before the last data shard: the packet is rebuilt early
	// (counted as Recovered) and the late original is dropped as a duplicate — still exactly once.
	got, st := run(t, 10, 3, 1000, 0, false, 1)
	if len(got) != 1000 || st.Lost != 0 {
		t.Fatalf("got %d unique, stats %+v", len(got), st)
	}
	for p, n := range got {
		if n != 1 {
			t.Fatalf("%q delivered %d times", p[:12], n)
		}
	}
}

func TestRecoversUnderLoss(t *testing.T) {
	for _, loss := range []float64{0.05, 0.10} {
		got, st := run(t, 10, 4, 5000, loss, false, 2)
		rate := float64(len(got)) / 5000
		t.Logf("loss %.0f%% -> delivered %.2f%%  recovered=%d lost=%d", loss*100, rate*100, st.Recovered, st.Lost)
		if rate < 0.985 {
			t.Fatalf("FEC 10+4 at %.0f%% loss delivered only %.2f%%", loss*100, rate*100)
		}
		if st.Recovered == 0 {
			t.Fatal("nothing recovered")
		}
	}
}

func TestDuplicatesSuppressed(t *testing.T) {
	got, st := run(t, 10, 3, 500, 0, true, 3)
	for _, n := range got {
		if n != 1 {
			t.Fatal("duplicate delivery")
		}
	}
	if len(got) != 500 || st.Dup == 0 {
		t.Fatalf("got %d, stats %+v", len(got), st)
	}
}

func TestNoFEC(t *testing.T) {
	got, _ := run(t, 0, 0, 300, 0, true, 4)
	if len(got) != 300 {
		t.Fatalf("got %d", len(got))
	}
}

func TestPartialGroupTimeout(t *testing.T) {
	key := proto.NewKey("0123456789abcdef")
	var parity int
	enc := NewEncoder(10, 3, 5*time.Millisecond, 1, key, func(b []byte, p bool) {
		if p {
			parity++
		}
	})
	enc.Send([]byte("a"))
	enc.Send([]byte("b"))
	time.Sleep(30 * time.Millisecond)
	enc.mu.Lock()
	defer enc.mu.Unlock()
	if parity != 1 { // ceil(2*3/10) = 1
		t.Fatalf("parity after timeout = %d, want 1", parity)
	}
}

// BenchmarkPipeline: encode + MAC + verify + decode of 1200-byte packets, FEC 10+3, no loss.
func BenchmarkPipeline(b *testing.B) {
	key := proto.NewKey("0123456789abcdef")
	dec := NewDecoder(func([]byte) {})
	var sh proto.Shard
	enc := NewEncoder(10, 3, time.Hour, 1, key, func(d []byte, _ bool) {
		body, err := key.Open(d)
		if err != nil {
			b.Fatal(err)
		}
		_ = proto.ParseShard(body, &sh)
		dec.Push(&sh)
	})
	pkt := bytes.Repeat([]byte{7}, 1200)
	b.SetBytes(int64(len(pkt)))
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		enc.Send(pkt)
	}
}
