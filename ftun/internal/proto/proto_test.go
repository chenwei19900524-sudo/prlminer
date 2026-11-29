package proto

import "testing"

func TestSealOpenTamper(t *testing.T) {
	k := NewKey("0123456789abcdef")
	b := k.Seal(AppendShard(make([]byte, 0, 64), &Shard{Session: 9, Group: 3, Idx: 1, N: 10, M: 3, Payload: []byte("hi")}))
	body, err := k.Open(b)
	if err != nil {
		t.Fatal(err)
	}
	var s Shard
	if err := ParseShard(body, &s); err != nil || s.Session != 9 || s.Group != 3 || string(s.Payload) != "hi" {
		t.Fatalf("parse: %v %+v", err, s)
	}
	b[10] ^= 1
	if _, err := k.Open(b); err == nil {
		t.Fatal("tampered packet accepted")
	}
	b[10] ^= 1
	if _, err := NewKey("another-key-123456").Open(b); err == nil {
		t.Fatal("wrong key accepted")
	}
}

func TestParseShardRejectsBadIndex(t *testing.T) {
	b := AppendShard(make([]byte, 0, 64), &Shard{N: 2, M: 1, Idx: 3, Payload: []byte("x")})
	var s Shard
	if ParseShard(b, &s) == nil {
		t.Fatal("idx >= n+m accepted")
	}
}
