package tunnel

import (
	"crypto/rand"
	"encoding/binary"
	"fmt"
	"log"
	"net"
	"sync"
	"sync/atomic"
	"time"

	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/fec"
	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/proto"
)

const (
	helloEvery = 500 * time.Millisecond
	deadAfter  = 3 * time.Second
	lossRing   = 32
)

type ClientConfig struct {
	Server     string // vps:port
	Key        string
	Listen     string // local UDP address WireGuard uses as its Endpoint, e.g. 127.0.0.1:51821
	Paths      []PathSpec
	Mode       int // proto.ModeBalance | proto.ModeRedundant
	K, M       int
	FECTimeout time.Duration
}

type hello struct {
	seq    uint32
	sentAt time.Time
	acked  bool
}

type clientPath struct {
	spec PathSpec
	id   uint8
	conn *net.UDPConn

	mu      sync.Mutex
	seq     uint32
	ring    [lossRing]hello
	rttMs   float64
	lastAck time.Time

	txBytes, rxBytes, txPkts, rxPkts atomic.Uint64
}

func (p *clientPath) alive(now time.Time) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return !p.lastAck.IsZero() && now.Sub(p.lastAck) < deadAfter
}

// loss over hellos old enough that their ack should have arrived
func (p *clientPath) loss(now time.Time) float64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	sent, acked := 0, 0
	for _, h := range p.ring {
		if h.sentAt.IsZero() || now.Sub(h.sentAt) < 1500*time.Millisecond {
			continue
		}
		sent++
		if h.acked {
			acked++
		}
	}
	if sent == 0 {
		return 0
	}
	return 1 - float64(acked)/float64(sent)
}

type Client struct {
	cfg     ClientConfig
	key     *proto.Key
	session uint32
	server  *net.UDPAddr
	local   *net.UDPConn
	wgAddr  atomic.Pointer[net.UDPAddr]
	paths   []*clientPath
	enc     *fec.Encoder
	dec     *fec.Decoder
	rr      atomic.Uint64
	started time.Time
}

func NewClient(cfg ClientConfig) (*Client, error) {
	if len(cfg.Paths) == 0 {
		cfg.Paths = []PathSpec{{Name: "default", Weight: 1}}
	}
	if len(cfg.Paths) > 32 {
		return nil, fmt.Errorf("最多 32 条路径")
	}
	srv, err := net.ResolveUDPAddr("udp4", cfg.Server)
	if err != nil {
		return nil, fmt.Errorf("解析服务器地址: %w", err)
	}
	var sid [4]byte
	if _, err := rand.Read(sid[:]); err != nil {
		return nil, err
	}
	c := &Client{cfg: cfg, key: proto.NewKey(cfg.Key), session: binary.BigEndian.Uint32(sid[:]), server: srv,
		started: time.Now()}

	c.local, err = listenUDP(cfg.Listen, "", 0)
	if err != nil {
		return nil, fmt.Errorf("监听本地 %s: %w", cfg.Listen, err)
	}
	for i, spec := range cfg.Paths {
		conn, err := listenUDP("0.0.0.0:0", spec.Dev, spec.Mark)
		if err != nil {
			return nil, fmt.Errorf("路径 %s: %w", spec.Name, err)
		}
		c.paths = append(c.paths, &clientPath{spec: spec, id: uint8(i), conn: conn})
	}
	c.enc = fec.NewEncoder(cfg.K, cfg.M, cfg.FECTimeout, c.session, c.key, c.emit)
	c.dec = fec.NewDecoder(func(pkt []byte) {
		if a := c.wgAddr.Load(); a != nil {
			_, _ = c.local.WriteToUDP(pkt, a)
		}
	})
	return c, nil
}

func (c *Client) Run() error {
	for _, p := range c.paths {
		go c.readPath(p)
	}
	go c.helloLoop()
	log.Printf("ftun client: session %08x, server %s, %d 条路径, 模式 %s, FEC %d+%d, 本地 %s",
		c.session, c.server, len(c.paths), modeName(c.cfg.Mode), c.cfg.K, c.cfg.M, c.local.LocalAddr())
	buf := make([]byte, fec.MaxPacket)
	for {
		n, from, err := c.local.ReadFromUDP(buf)
		if err != nil {
			return err
		}
		if a := c.wgAddr.Load(); a == nil || !a.IP.Equal(from.IP) || a.Port != from.Port {
			c.wgAddr.Store(from)
		}
		c.enc.Send(buf[:n])
	}
}

// emit sends one sealed datagram according to the multipath mode.
func (c *Client) emit(b []byte, parity bool) {
	now := time.Now()
	alive := make([]*clientPath, 0, len(c.paths))
	for _, p := range c.paths {
		if p.alive(now) {
			alive = append(alive, p)
		}
	}
	if len(alive) == 0 {
		alive = c.paths // nothing confirmed yet: try everything
	}
	if c.cfg.Mode == proto.ModeRedundant {
		for _, p := range alive {
			c.send(p, b)
		}
		return
	}
	total := 0
	for _, p := range alive {
		total += p.spec.Weight
	}
	x := int(c.rr.Add(1) % uint64(total))
	for _, p := range alive {
		if x < p.spec.Weight {
			c.send(p, b)
			return
		}
		x -= p.spec.Weight
	}
}

func (c *Client) send(p *clientPath, b []byte) {
	if _, err := p.conn.WriteToUDP(b, c.server); err == nil {
		p.txBytes.Add(uint64(len(b)))
		p.txPkts.Add(1)
	}
}

func (c *Client) helloLoop() {
	buf := make([]byte, 0, 64)
	t := time.NewTicker(helloEvery)
	defer t.Stop()
	for {
		now := time.Now()
		for _, p := range c.paths {
			p.mu.Lock()
			p.seq++
			seq := p.seq
			p.ring[seq%lossRing] = hello{seq: seq, sentAt: now}
			p.mu.Unlock()
			buf = proto.AppendHello(buf[:0], proto.TypeHello, &proto.Hello{Session: c.session, Path: p.id,
				Mode: uint8(c.cfg.Mode), K: uint8(c.cfg.K), M: uint8(c.cfg.M), Seq: seq, Millis: now.UnixMilli()})
			buf = c.key.Seal(buf)
			_, _ = p.conn.WriteToUDP(buf, c.server)
		}
		<-t.C
	}
}

func (c *Client) readPath(p *clientPath) {
	buf := make([]byte, fec.MaxPacket)
	var sh proto.Shard
	var h proto.Hello
	for {
		n, from, err := p.conn.ReadFromUDP(buf)
		if err != nil {
			log.Printf("路径 %s 读取失败: %v", p.spec.Name, err)
			return
		}
		if !from.IP.Equal(c.server.IP) || from.Port != c.server.Port {
			continue
		}
		b, err := c.key.Open(buf[:n])
		if err != nil || proto.Session(b) != c.session {
			continue
		}
		p.rxBytes.Add(uint64(n))
		p.rxPkts.Add(1)
		switch proto.Type(b) {
		case proto.TypeShard:
			if proto.ParseShard(b, &sh) == nil {
				c.dec.Push(&sh)
			}
		case proto.TypeHelloAck:
			if proto.ParseHello(b, &h) == nil && h.Path == p.id {
				now := time.Now()
				p.mu.Lock()
				slot := &p.ring[h.Seq%lossRing]
				if slot.seq == h.Seq && !slot.acked {
					slot.acked = true
					rtt := float64(now.Sub(slot.sentAt).Microseconds()) / 1000
					if p.rttMs == 0 {
						p.rttMs = rtt
					} else {
						p.rttMs = p.rttMs*0.8 + rtt*0.2
					}
					p.lastAck = now
				}
				p.mu.Unlock()
			}
		}
	}
}

// ---------------------------------------------------------------- status

type PathStatus struct {
	Name    string  `json:"name"`
	Dev     string  `json:"dev,omitempty"`
	Mark    string  `json:"mark,omitempty"`
	Weight  int     `json:"weight"`
	Alive   bool    `json:"alive"`
	RttMs   float64 `json:"rtt_ms"`
	Loss    float64 `json:"loss"`
	TxBytes uint64  `json:"tx_bytes"`
	RxBytes uint64  `json:"rx_bytes"`
	TxPkts  uint64  `json:"tx_pkts"`
	RxPkts  uint64  `json:"rx_pkts"`
}

type FECStatus struct {
	K          int    `json:"k"`
	M          int    `json:"m"`
	DataSent   uint64 `json:"data_sent"`
	ParitySent uint64 `json:"parity_sent"`
	DataRecv   uint64 `json:"data_recv"`
	Recovered  uint64 `json:"recovered"`
	Duplicate  uint64 `json:"duplicate"`
	Lost       uint64 `json:"lost"`
}

type ClientStatus struct {
	Role    string       `json:"role"`
	Session string       `json:"session"`
	Server  string       `json:"server"`
	Mode    string       `json:"mode"`
	Uptime  int64        `json:"uptime_s"`
	WGPeer  string       `json:"wg_peer"`
	Paths   []PathStatus `json:"paths"`
	FEC     FECStatus    `json:"fec"`
}

func (c *Client) Status() any {
	now := time.Now()
	st := ClientStatus{Role: "client", Session: fmt.Sprintf("%08x", c.session), Server: c.server.String(),
		Mode: modeName(c.cfg.Mode), Uptime: int64(now.Sub(c.started).Seconds())}
	if a := c.wgAddr.Load(); a != nil {
		st.WGPeer = a.String()
	}
	for _, p := range c.paths {
		ps := PathStatus{Name: p.spec.Name, Dev: p.spec.Dev, Weight: p.spec.Weight, Alive: p.alive(now),
			Loss: p.loss(now), TxBytes: p.txBytes.Load(), RxBytes: p.rxBytes.Load(), TxPkts: p.txPkts.Load(),
			RxPkts: p.rxPkts.Load()}
		if p.spec.Mark != 0 {
			ps.Mark = fmt.Sprintf("0x%x", p.spec.Mark)
		}
		p.mu.Lock()
		ps.RttMs = p.rttMs
		p.mu.Unlock()
		st.Paths = append(st.Paths, ps)
	}
	ds := c.dec.Stats()
	st.FEC = FECStatus{K: c.cfg.K, M: c.cfg.M, DataSent: c.enc.DataSent.Load(), ParitySent: c.enc.ParitySent.Load(),
		DataRecv: ds.Data, Recovered: ds.Recovered, Duplicate: ds.Dup, Lost: ds.Lost}
	return st
}

func modeName(m int) string {
	if m == proto.ModeRedundant {
		return "redundant"
	}
	return "balance"
}
