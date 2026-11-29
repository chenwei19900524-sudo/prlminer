// Package fec implements low-latency packet-level Reed-Solomon FEC.
//
// Data packets are sent immediately as they arrive (no batching delay); after k packets, or
// after a short timeout for partial groups, m' = ceil(n*m/k) parity shards are sent for the group.
// The receiver delivers data shards as soon as they arrive and uses parity only to rebuild
// packets that were lost.
package fec

import (
	"encoding/binary"
	"sync"
	"sync/atomic"
	"time"

	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/proto"
	"github.com/klauspost/reedsolomon"
)

const MaxPacket = 65535

type codecCache struct {
	mu sync.Mutex
	m  map[[2]int]reedsolomon.Encoder
}

func (c *codecCache) get(n, m int) (reedsolomon.Encoder, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.m == nil {
		c.m = map[[2]int]reedsolomon.Encoder{}
	}
	if e, ok := c.m[[2]int{n, m}]; ok {
		return e, nil
	}
	e, err := reedsolomon.New(n, m)
	if err != nil {
		return nil, err
	}
	c.m[[2]int{n, m}] = e
	return e, nil
}

var codecs codecCache

// ---------------------------------------------------------------- encoder

type Encoder struct {
	mu      sync.Mutex
	k, m    int
	timeout time.Duration
	session uint32
	key     *proto.Key
	emit    func(datagram []byte, parity bool) // must not retain the slice

	group  uint32
	pkts   [][]byte // framed (len-prefixed) copies of this group's packets
	maxLen int
	gen    uint64
	buf    []byte

	ParitySent atomic.Uint64
	DataSent   atomic.Uint64
}

// NewEncoder: k data shards + m parity shards per group; k==0 or m==0 disables FEC.
func NewEncoder(k, m int, timeout time.Duration, session uint32, key *proto.Key, emit func([]byte, bool)) *Encoder {
	if k <= 0 || m <= 0 {
		k, m = 1, 0
	}
	return &Encoder{k: k, m: m, timeout: timeout, session: session, key: key, emit: emit,
		buf: make([]byte, 0, 2048)}
}

func (e *Encoder) Send(pkt []byte) {
	if len(pkt) > MaxPacket-2 {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()

	idx := len(e.pkts)
	framed := make([]byte, 2+len(pkt))
	binary.BigEndian.PutUint16(framed, uint16(len(pkt)))
	copy(framed[2:], pkt)

	e.buf = proto.AppendShard(e.buf[:0], &proto.Shard{Session: e.session, Group: e.group, Idx: uint8(idx),
		N: uint8(e.k), M: uint8(e.m), Payload: framed})
	e.buf = e.key.Seal(e.buf)
	e.emit(e.buf, false)
	e.DataSent.Add(1)

	if e.m == 0 {
		e.group++
		return
	}
	e.pkts = append(e.pkts, framed)
	if len(framed) > e.maxLen {
		e.maxLen = len(framed)
	}
	if len(e.pkts) >= e.k {
		e.flushLocked()
	} else if idx == 0 {
		gen := e.gen
		time.AfterFunc(e.timeout, func() {
			e.mu.Lock()
			if e.gen == gen {
				e.flushLocked()
			}
			e.mu.Unlock()
		})
	}
}

func (e *Encoder) flushLocked() {
	n := len(e.pkts)
	if n == 0 {
		return
	}
	mm := (n*e.m + e.k - 1) / e.k
	if mm < 1 {
		mm = 1
	}
	if codec, err := codecs.get(n, mm); err == nil {
		shards := make([][]byte, n+mm)
		for i, p := range e.pkts {
			s := make([]byte, e.maxLen)
			copy(s, p)
			shards[i] = s
		}
		for i := n; i < n+mm; i++ {
			shards[i] = make([]byte, e.maxLen)
		}
		if codec.Encode(shards) == nil {
			for i := n; i < n+mm; i++ {
				e.buf = proto.AppendShard(e.buf[:0], &proto.Shard{Session: e.session, Group: e.group,
					Idx: uint8(i), N: uint8(n), M: uint8(mm), ShardLen: uint16(e.maxLen), Payload: shards[i]})
				e.buf = e.key.Seal(e.buf)
				e.emit(e.buf, true)
				e.ParitySent.Add(1)
			}
		}
	}
	e.pkts = e.pkts[:0]
	e.maxLen = 0
	e.group++
	e.gen++
}

// ---------------------------------------------------------------- decoder

const (
	groupTTL = time.Second
	window   = 1 << 16 // groups older than highest-window are dropped as stale
)

type group struct {
	n, m      int // real sizes, known once a parity shard arrives
	shardLen  int
	shards    [][]byte
	delivered []bool
	nDeliv    int
	nHave     int
	born      time.Time
	done      bool
}

type Stats struct {
	Data, Recovered, Dup, Lost, Bad uint64
}

type Decoder struct {
	mu          sync.Mutex
	groups      map[uint32]*group
	highest     uint32
	haveHighest bool
	deliver     func(pkt []byte) // must not retain
	st          Stats
	lastSweep   time.Time
}

func NewDecoder(deliver func([]byte)) *Decoder {
	return &Decoder{groups: map[uint32]*group{}, deliver: deliver, lastSweep: time.Now()}
}

func (d *Decoder) Stats() Stats {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.st
}

func unframe(p []byte) ([]byte, bool) {
	if len(p) < 2 {
		return nil, false
	}
	n := int(binary.BigEndian.Uint16(p))
	if n > len(p)-2 {
		return nil, false
	}
	return p[2 : 2+n], true
}

func (d *Decoder) Push(s *proto.Shard) {
	d.mu.Lock()
	defer d.mu.Unlock()
	now := time.Now()
	if now.Sub(d.lastSweep) > 200*time.Millisecond {
		d.sweep(now)
	}

	if d.haveHighest {
		diff := int32(s.Group - d.highest)
		if diff < -window {
			d.st.Bad++
			return
		}
		if diff > 0 {
			d.highest = s.Group
		}
	} else {
		d.highest, d.haveHighest = s.Group, true
	}

	isData := s.ShardLen == 0
	// FEC disabled on the sender: deliver directly; only dedup matters (redundant multipath)
	if isData && s.M == 0 {
		g := d.groups[s.Group]
		if g != nil {
			d.st.Dup++
			return
		}
		d.groups[s.Group] = &group{born: now, done: true}
		if pkt, ok := unframe(s.Payload); ok {
			d.st.Data++
			d.deliver(pkt)
		} else {
			d.st.Bad++
		}
		return
	}

	g := d.groups[s.Group]
	if g == nil {
		size := int(s.N) + int(s.M) // first shard's view of the group: k+m (data) or n+m' (parity), both cover it
		g = &group{shards: make([][]byte, size), delivered: make([]bool, size), born: now}
		d.groups[s.Group] = g
	}
	if !g.done && int(s.Idx) >= len(g.shards) {
		d.st.Bad++
		return
	}
	if g.done || g.shards[s.Idx] != nil {
		d.st.Dup++
		return
	}
	g.shards[s.Idx] = append([]byte(nil), s.Payload...)
	g.nHave++

	if isData {
		if pkt, ok := unframe(s.Payload); ok {
			g.delivered[s.Idx] = true
			g.nDeliv++
			d.st.Data++
			d.deliver(pkt)
		} else {
			d.st.Bad++
		}
	} else if g.n == 0 {
		g.n, g.m, g.shardLen = int(s.N), int(s.M), int(s.ShardLen)
	} else if int(s.N) != g.n || int(s.ShardLen) != g.shardLen {
		d.st.Bad++
		return
	}
	d.tryRecover(g)
}

func (d *Decoder) tryRecover(g *group) {
	if g.n == 0 {
		return
	}
	if g.nDeliv >= g.n {
		d.finish(g)
		return
	}
	if g.nHave < g.n {
		return
	}
	codec, err := codecs.get(g.n, g.m)
	if err != nil {
		d.finish(g)
		return
	}
	shards := make([][]byte, g.n+g.m)
	for i := range shards {
		s := g.shards[i]
		if s == nil {
			continue
		}
		if len(s) > g.shardLen {
			d.st.Bad++
			d.finish(g)
			return
		}
		if len(s) < g.shardLen {
			p := make([]byte, g.shardLen)
			copy(p, s)
			s = p
		}
		shards[i] = s
	}
	if err := codec.ReconstructData(shards); err != nil {
		d.st.Bad++
		d.finish(g)
		return
	}
	for i := 0; i < g.n; i++ {
		if g.delivered[i] {
			continue
		}
		if pkt, ok := unframe(shards[i]); ok {
			d.st.Recovered++
			d.deliver(pkt)
		} else {
			d.st.Bad++
		}
	}
	g.nDeliv = g.n
	d.finish(g)
}

func (d *Decoder) finish(g *group) {
	g.done = true
	g.shards = nil
	g.delivered = nil
}

func (d *Decoder) sweep(now time.Time) {
	d.lastSweep = now
	for id, g := range d.groups {
		if now.Sub(g.born) < groupTTL {
			continue
		}
		if !g.done && g.n > 0 && g.nDeliv < g.n {
			d.st.Lost += uint64(g.n - g.nDeliv)
		}
		delete(d.groups, id)
	}
}
