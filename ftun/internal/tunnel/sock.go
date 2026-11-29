package tunnel

import (
	"context"
	"fmt"
	"net"
	"strconv"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

const sockBuf = 8 << 20

// PathSpec describes one uplink: "name" or "name:dev=eth1,mark=0x10065".
// dev binds the socket to an interface (SO_BINDTODEVICE); mark sets SO_MARK so policy routing
// (e.g. mwr's per-WAN probe table) sends it out of that WAN's own gateway.
type PathSpec struct {
	Name   string
	Dev    string
	Mark   int
	Weight int
}

func ParsePath(s string) (PathSpec, error) {
	p := PathSpec{Weight: 1}
	name, opts, _ := strings.Cut(s, ":")
	p.Name = name
	if p.Name == "" {
		return p, fmt.Errorf("path %q: missing name", s)
	}
	if opts == "" {
		return p, nil
	}
	for _, kv := range strings.Split(opts, ",") {
		k, v, ok := strings.Cut(kv, "=")
		if !ok {
			return p, fmt.Errorf("path %q: bad option %q", s, kv)
		}
		switch k {
		case "dev":
			p.Dev = v
		case "mark":
			n, err := strconv.ParseInt(v, 0, 64)
			if err != nil || n < 0 || n > 0xffffffff {
				return p, fmt.Errorf("path %q: bad mark %q", s, v)
			}
			p.Mark = int(n)
		case "weight":
			n, err := strconv.Atoi(v)
			if err != nil || n < 1 || n > 100 {
				return p, fmt.Errorf("path %q: weight must be 1-100", s)
			}
			p.Weight = n
		default:
			return p, fmt.Errorf("path %q: unknown option %q (dev, mark, weight)", s, k)
		}
	}
	return p, nil
}

func listenUDP(laddr string, dev string, mark int) (*net.UDPConn, error) {
	lc := net.ListenConfig{Control: func(network, address string, c syscall.RawConn) error {
		var serr error
		err := c.Control(func(fd uintptr) {
			if mark != 0 {
				if serr = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_MARK, mark); serr != nil {
					serr = fmt.Errorf("SO_MARK (需要 root/CAP_NET_ADMIN): %w", serr)
					return
				}
			}
			if dev != "" {
				if serr = unix.BindToDevice(int(fd), dev); serr != nil {
					serr = fmt.Errorf("SO_BINDTODEVICE %s: %w", dev, serr)
					return
				}
			}
		})
		if err != nil {
			return err
		}
		return serr
	}}
	pc, err := lc.ListenPacket(context.Background(), "udp4", laddr)
	if err != nil {
		return nil, err
	}
	c := pc.(*net.UDPConn)
	_ = c.SetReadBuffer(sockBuf)
	_ = c.SetWriteBuffer(sockBuf)
	return c, nil
}
