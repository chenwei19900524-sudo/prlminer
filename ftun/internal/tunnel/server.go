package tunnel

import (
	"fmt"
	"log"
	"net"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/fec"
	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/proto"
)

const (
	maxSessions    = 64
	sessionIdle    = 60 * time.Second
	pathIdle       = 5 * time.Second
	helloClockSkew = 120 * time.Second
)

type ServerConfig struct {
	Listen     string // public UDP address, e.g. 0.0.0.0:4500
	Key        string
	WG         string        // local WireGuard endpoint, e.g. 127.0.0.1:51820
	FECTimeout time.Duration // FEC k/m come from each client's hello
}

type serverPath struct {
	addr     *net.UDPAddr
	lastSeen time.Time
	lastSeq  uint32
}

type session struct {
	id      uint32
	mode    atomic.Uint32
	wg      *net.UDPConn
	enc     *fec.Encoder
	dec     *fec.Decoder
	k, m    int
	born    time.Time
	mu      sync.Mutex
	paths   map[uint8]*serverPath
	last    time.Time
	rr      atomic.Uint64
	txBytes atomic.Uint64
	rxBytes atomic.Uint64
	closed  atomic.Bool
}

type Server struct {
	cfg     ServerConfig
	key     *proto.Key
	conn    *net.UDPConn
	wgAddr  *net.UDPAddr
	mu      sync.Mutex
	sess    map[uint32]*session
	started time.Time
}

func NewServer(cfg ServerConfig) (*Server, error) {
	wg, err := net.ResolveUDPAddr("udp4", cfg.WG)
	if err != nil {
		return nil, fmt.Errorf("解析 WireGuard 地址: %w", err)
	}
	conn, err := listenUDP(cfg.Listen, "", 0)
	if err != nil {
		return nil, fmt.Errorf("监听 %s: %w", cfg.Listen, err)
	}
	return &Server{cfg: cfg, key: proto.NewKey(cfg.Key), conn: conn, wgAddr: wg, sess: map[uint32]*session{},
		started: time.Now()}, nil
}

func (s *Server) Run() error {
	log.Printf("ftun server: 监听 %s, 转发到 WireGuard %s (FEC 和多线路模式跟随客户端设置)", s.conn.LocalAddr(), s.wgAddr)
	go s.reaper()
	buf := make([]byte, fec.MaxPacket)
	var sh proto.Shard
	var h proto.Hello
	ack := make([]byte, 0, 64)
	for {
		n, from, err := s.conn.ReadFromUDP(buf)
		if err != nil {
			return err
		}
		b, err := s.key.Open(buf[:n])
		if err != nil {
			continue
		}
		switch proto.Type(b) {
		case proto.TypeHello:
			if proto.ParseHello(b, &h) != nil {
				continue
			}
			ss := s.onHello(&h, from)
			if ss == nil {
				continue
			}
			ss.rxBytes.Add(uint64(n))
			ack = proto.AppendHello(ack[:0], proto.TypeHelloAck, &h)
			ack = s.key.Seal(ack)
			_, _ = s.conn.WriteToUDP(ack, from)
		case proto.TypeShard:
			s.mu.Lock()
			ss := s.sess[proto.Session(b)]
			s.mu.Unlock()
			if ss == nil || proto.ParseShard(b, &sh) != nil {
				continue
			}
			ss.rxBytes.Add(uint64(n))
			ss.dec.Push(&sh)
		}
	}
}

func (s *Server) onHello(h *proto.Hello, from *net.UDPAddr) *session {
	now := time.Now()
	skew := now.Sub(time.UnixMilli(h.Millis))
	if skew > helloClockSkew || skew < -helloClockSkew {
		return nil // replayed or clocks way off
	}
	s.mu.Lock()
	ss := s.sess[h.Session]
	if ss == nil {
		if len(s.sess) >= maxSessions {
			s.mu.Unlock()
			return nil
		}
		var err error
		ss, err = s.newSession(h.Session, int(h.K), int(h.M))
		if err != nil {
			s.mu.Unlock()
			log.Printf("新建会话失败: %v", err)
			return nil
		}
		s.sess[h.Session] = ss
		log.Printf("会话 %08x 建立 (来自 %s, FEC %d+%d)", h.Session, from, h.K, h.M)
	}
	s.mu.Unlock()

	ss.mu.Lock()
	defer ss.mu.Unlock()
	p := ss.paths[h.Path]
	if p != nil && int32(h.Seq-p.lastSeq) <= 0 {
		return nil // replay of an older hello
	}
	if p == nil {
		p = &serverPath{}
		ss.paths[h.Path] = p
	}
	if p.addr == nil || !p.addr.IP.Equal(from.IP) || p.addr.Port != from.Port {
		log.Printf("会话 %08x 路径 %d -> %s", h.Session, h.Path, from)
	}
	p.addr, p.lastSeen, p.lastSeq = from, now, h.Seq
	ss.last = now
	ss.mode.Store(uint32(h.Mode))
	return ss
}

func (s *Server) newSession(id uint32, k, m int) (*session, error) {
	wg, err := net.DialUDP("udp4", nil, s.wgAddr)
	if err != nil {
		return nil, err
	}
	_ = wg.SetReadBuffer(sockBuf)
	_ = wg.SetWriteBuffer(sockBuf)
	ss := &session{id: id, wg: wg, paths: map[uint8]*serverPath{}, born: time.Now(), last: time.Now(), k: k, m: m}
	ss.enc = fec.NewEncoder(k, m, s.cfg.FECTimeout, id, s.key, func(b []byte, _ bool) { s.emit(ss, b) })
	ss.dec = fec.NewDecoder(func(pkt []byte) { _, _ = wg.Write(pkt) })
	go func() {
		buf := make([]byte, fec.MaxPacket)
		for {
			n, err := wg.Read(buf)
			if err != nil {
				if !ss.closed.Load() {
					log.Printf("会话 %08x 读取 WireGuard 失败: %v", id, err)
				}
				return
			}
			ss.enc.Send(buf[:n])
		}
	}()
	return ss, nil
}

func (s *Server) emit(ss *session, b []byte) {
	now := time.Now()
	ss.mu.Lock()
	ids := make([]int, 0, len(ss.paths))
	for id, p := range ss.paths {
		if now.Sub(p.lastSeen) < pathIdle {
			ids = append(ids, int(id))
		}
	}
	sort.Ints(ids)
	addrs := make([]*net.UDPAddr, 0, len(ids))
	for _, id := range ids {
		addrs = append(addrs, ss.paths[uint8(id)].addr)
	}
	ss.mu.Unlock()
	if len(addrs) == 0 {
		return
	}
	if ss.mode.Load() == proto.ModeRedundant {
		for _, a := range addrs {
			if _, err := s.conn.WriteToUDP(b, a); err == nil {
				ss.txBytes.Add(uint64(len(b)))
			}
		}
		return
	}
	a := addrs[ss.rr.Add(1)%uint64(len(addrs))]
	if _, err := s.conn.WriteToUDP(b, a); err == nil {
		ss.txBytes.Add(uint64(len(b)))
	}
}

func (s *Server) reaper() {
	for range time.Tick(5 * time.Second) {
		now := time.Now()
		s.mu.Lock()
		for id, ss := range s.sess {
			ss.mu.Lock()
			idle := now.Sub(ss.last) > sessionIdle
			ss.mu.Unlock()
			if idle {
				ss.closed.Store(true)
				_ = ss.wg.Close()
				delete(s.sess, id)
				log.Printf("会话 %08x 超时关闭", id)
			}
		}
		s.mu.Unlock()
	}
}

// ---------------------------------------------------------------- status

type ServerPathStatus struct {
	ID       int    `json:"id"`
	Addr     string `json:"addr"`
	Alive    bool   `json:"alive"`
	LastSeen int64  `json:"last_seen_ms_ago"`
}

type SessionStatus struct {
	ID      string             `json:"id"`
	Mode    string             `json:"mode"`
	Uptime  int64              `json:"uptime_s"`
	TxBytes uint64             `json:"tx_bytes"`
	RxBytes uint64             `json:"rx_bytes"`
	Paths   []ServerPathStatus `json:"paths"`
	FEC     FECStatus          `json:"fec"`
}

type ServerStatus struct {
	Role     string          `json:"role"`
	Listen   string          `json:"listen"`
	Uptime   int64           `json:"uptime_s"`
	Sessions []SessionStatus `json:"sessions"`
}

func (s *Server) Status() any {
	now := time.Now()
	st := ServerStatus{Role: "server", Listen: s.conn.LocalAddr().String(), Uptime: int64(now.Sub(s.started).Seconds()),
		Sessions: []SessionStatus{}}
	s.mu.Lock()
	list := make([]*session, 0, len(s.sess))
	for _, ss := range s.sess {
		list = append(list, ss)
	}
	s.mu.Unlock()
	sort.Slice(list, func(i, j int) bool { return list[i].born.Before(list[j].born) })
	for _, ss := range list {
		ds := ss.dec.Stats()
		x := SessionStatus{ID: fmt.Sprintf("%08x", ss.id), Mode: modeName(int(ss.mode.Load())),
			Uptime: int64(now.Sub(ss.born).Seconds()), TxBytes: ss.txBytes.Load(), RxBytes: ss.rxBytes.Load(),
			FEC: FECStatus{K: ss.k, M: ss.m, DataSent: ss.enc.DataSent.Load(), ParitySent: ss.enc.ParitySent.Load(),
				DataRecv: ds.Data, Recovered: ds.Recovered, Duplicate: ds.Dup, Lost: ds.Lost}}
		ss.mu.Lock()
		for id, p := range ss.paths {
			x.Paths = append(x.Paths, ServerPathStatus{ID: int(id), Addr: p.addr.String(),
				Alive: now.Sub(p.lastSeen) < pathIdle, LastSeen: now.Sub(p.lastSeen).Milliseconds()})
		}
		ss.mu.Unlock()
		sort.Slice(x.Paths, func(i, j int) bool { return x.Paths[i].ID < x.Paths[j].ID })
		st.Sessions = append(st.Sessions, x)
	}
	return st
}
