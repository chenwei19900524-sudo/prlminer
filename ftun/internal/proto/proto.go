// Package proto defines the ftun wire format.
//
// Every datagram:  header | body | mac(8)
//
//	common header (6 bytes):  magic 'F'(1) | type(1) | session(4)
//
//	TypeShard  body: group(4) | idx(1) | n(1) | m(1) | flags(1) | shardLen(2) | payload
//	    idx <  n : data shard, payload = len(2) | packet   (sent unpadded, zero added latency)
//	    idx >= n : parity shard, payload = shardLen bytes; n/m are the group's real sizes
//	    In a data shard, n is the encoder's configured k (the real n is only known once parity is sent).
//	TypeHello / TypeHelloAck body: path(1) | mode(1) | k(1) | m(1) | seq(4) | unixMilli(8)
//	    the client is the single source of truth for mode and FEC; the server mirrors them.
//
// mac = HMAC-SHA256(key, everything before mac)[:8]. The tunnelled payload is WireGuard,
// which carries its own encryption; the MAC stops forged shards/hellos (path hijack, reflection).
package proto

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"hash"
	"sync"
)

const (
	Magic        = 'F'
	TypeShard    = 1
	TypeHello    = 2
	TypeHelloAck = 3

	CommonLen   = 6
	ShardHdrLen = CommonLen + 10
	HelloLen    = CommonLen + 16
	MacLen      = 8

	// Overhead is the bytes ftun adds on top of a tunnelled packet in a data shard.
	Overhead = ShardHdrLen + 2 + MacLen
)

const (
	ModeBalance   = 0
	ModeRedundant = 1
)

var ErrBad = errors.New("bad packet")

type Key struct {
	key  []byte
	pool sync.Pool
}

func NewKey(psk string) *Key {
	sum := sha256.Sum256([]byte("ftun-v1:" + psk))
	k := &Key{key: sum[:]}
	k.pool.New = func() any { return hmac.New(sha256.New, k.key) }
	return k
}

func (k *Key) mac(dst, data []byte) {
	h := k.pool.Get().(hash.Hash)
	h.Reset()
	h.Write(data)
	var sum [32]byte
	copy(dst, h.Sum(sum[:0])[:MacLen])
	k.pool.Put(h)
}

// Seal appends the MAC to b (b must have MacLen spare capacity or it will grow).
func (k *Key) Seal(b []byte) []byte {
	n := len(b)
	b = append(b, make([]byte, MacLen)...)
	k.mac(b[n:], b[:n])
	return b
}

// Open verifies the MAC and returns the datagram without it.
func (k *Key) Open(b []byte) ([]byte, error) {
	if len(b) < CommonLen+MacLen || b[0] != Magic {
		return nil, ErrBad
	}
	n := len(b) - MacLen
	var want [MacLen]byte
	k.mac(want[:], b[:n])
	if !hmac.Equal(want[:], b[n:]) {
		return nil, ErrBad
	}
	return b[:n], nil
}

func Type(b []byte) byte      { return b[1] }
func Session(b []byte) uint32 { return binary.BigEndian.Uint32(b[2:6]) }
func putCommon(b []byte, t byte, s uint32) {
	b[0] = Magic
	b[1] = t
	binary.BigEndian.PutUint32(b[2:6], s)
}

type Shard struct {
	Session  uint32
	Group    uint32
	Idx      uint8
	N, M     uint8
	ShardLen uint16
	Payload  []byte
}

// AppendShard writes header+payload into dst[:0] (MAC not included).
func AppendShard(dst []byte, s *Shard) []byte {
	dst = dst[:ShardHdrLen]
	putCommon(dst, TypeShard, s.Session)
	binary.BigEndian.PutUint32(dst[6:10], s.Group)
	dst[10] = s.Idx
	dst[11] = s.N
	dst[12] = s.M
	dst[13] = 0
	binary.BigEndian.PutUint16(dst[14:16], s.ShardLen)
	return append(dst, s.Payload...)
}

func ParseShard(b []byte, s *Shard) error {
	if len(b) < ShardHdrLen {
		return ErrBad
	}
	s.Session = Session(b)
	s.Group = binary.BigEndian.Uint32(b[6:10])
	s.Idx, s.N, s.M = b[10], b[11], b[12]
	s.ShardLen = binary.BigEndian.Uint16(b[14:16])
	s.Payload = b[ShardHdrLen:]
	if s.N == 0 || int(s.Idx) >= int(s.N)+int(s.M) {
		return ErrBad
	}
	// data shards carry ShardLen 0; parity shards carry the group's padded shard length
	if s.ShardLen != 0 && int(s.ShardLen) != len(s.Payload) {
		return ErrBad
	}
	return nil
}

type Hello struct {
	Session uint32
	Path    uint8
	Mode    uint8
	K, M    uint8
	Seq     uint32
	Millis  int64
}

func AppendHello(dst []byte, t byte, h *Hello) []byte {
	dst = dst[:HelloLen]
	putCommon(dst, t, h.Session)
	dst[6] = h.Path
	dst[7] = h.Mode
	dst[8] = h.K
	dst[9] = h.M
	binary.BigEndian.PutUint32(dst[10:14], h.Seq)
	binary.BigEndian.PutUint64(dst[14:22], uint64(h.Millis))
	return dst
}

func ParseHello(b []byte, h *Hello) error {
	if len(b) != HelloLen {
		return ErrBad
	}
	h.Session = Session(b)
	h.Path, h.Mode, h.K, h.M = b[6], b[7], b[8], b[9]
	h.Seq = binary.BigEndian.Uint32(b[10:14])
	h.Millis = int64(binary.BigEndian.Uint64(b[14:22]))
	if int(h.K)+int(h.M) > 200 || (h.K == 0) != (h.M == 0) {
		return ErrBad
	}
	return nil
}
