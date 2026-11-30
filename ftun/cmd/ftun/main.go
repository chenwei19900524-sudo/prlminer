// ftun: FEC + multipath UDP transport for WireGuard over lossy long-haul links.
package main

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/proto"
	"github.com/chenwei19900524-sudo/prlminer/ftun/internal/tunnel"
)

var version = "0.1.0"

type multiFlag []string

func (m *multiFlag) String() string     { return strings.Join(*m, " ") }
func (m *multiFlag) Set(v string) error { *m = append(*m, v); return nil }

func usage() {
	fmt.Fprintf(os.Stderr, `ftun %s — 给 WireGuard 用的 FEC 纠错 + 多线路传输层

用法:
  ftun server -listen 0.0.0.0:4500 -key-file /etc/ftun/key -wg 127.0.0.1:51820
  ftun client -server VPS:4500 -key-file /etc/ftun/key -listen 127.0.0.1:51821 \
              -path ct:dev=eth1,mark=0x10065 -path cu:dev=ppp0,mark=0x10066 -mode balance
  ftun status [-addr 127.0.0.1:7071] [-json]
  ftun genkey

各子命令加 -h 查看参数。
`, version)
}

func main() {
	log.SetFlags(log.LstdFlags)
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	switch os.Args[1] {
	case "server":
		runServer(os.Args[2:])
	case "client":
		runClient(os.Args[2:])
	case "status":
		runStatus(os.Args[2:])
	case "genkey":
		b := make([]byte, 32)
		if _, err := rand.Read(b); err != nil {
			log.Fatal(err)
		}
		fmt.Println(base64.RawURLEncoding.EncodeToString(b))
	case "base64":
		// used by the OpenWrt setup script: BusyBox there often has no base64 applet
		b, err := io.ReadAll(os.Stdin)
		if err != nil {
			log.Fatal(err)
		}
		if len(os.Args) > 2 && os.Args[2] == "-d" {
			out, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(b)))
			if err != nil {
				log.Fatal(err)
			}
			os.Stdout.Write(out)
		} else {
			fmt.Println(base64.StdEncoding.EncodeToString(b))
		}
	case "version", "-v", "--version":
		fmt.Println("ftun", version)
	default:
		usage()
		os.Exit(2)
	}
}

func parseFEC(s string) (int, int) {
	k, m, ok := strings.Cut(s, ",")
	kk, err1 := strconv.Atoi(k)
	mm, err2 := strconv.Atoi(m)
	if !ok || err1 != nil || err2 != nil || kk < 0 || mm < 0 || kk+mm > 200 || (kk == 0) != (mm == 0) {
		log.Fatalf("-fec 格式为 k,m (例如 10,3；0,0 关闭)，且 k+m <= 200")
	}
	return kk, mm
}

func readKey(key, keyFile string) string {
	if keyFile != "" {
		b, err := os.ReadFile(keyFile)
		if err != nil {
			log.Fatalf("读取密钥文件: %v", err)
		}
		key = strings.TrimSpace(string(b))
	}
	if key == "" {
		key = os.Getenv("FTUN_KEY")
	}
	if len(key) < 16 {
		log.Fatal("需要 -key-file / -key / 环境变量 FTUN_KEY，且至少 16 个字符（用 ftun genkey 生成）")
	}
	return key
}

func serveStatus(addr string, fn func() any) {
	if addr == "" {
		return
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		enc := json.NewEncoder(w)
		enc.SetIndent("", "  ")
		_ = enc.Encode(fn())
	})
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		log.Printf("状态接口监听 %s 失败: %v", addr, err)
		return
	}
	go func() { _ = http.Serve(ln, mux) }()
}

func runServer(args []string) {
	fs := flag.NewFlagSet("server", flag.ExitOnError)
	listen := fs.String("listen", "0.0.0.0:4500", "对外监听的 UDP 地址")
	key := fs.String("key", "", "预共享密钥（建议用 -key-file）")
	keyFile := fs.String("key-file", "", "预共享密钥文件")
	wg := fs.String("wg", "127.0.0.1:51820", "本机 WireGuard 监听地址")
	fecTimeout := fs.Duration("fec-timeout", 4*time.Millisecond, "不满 k 个包时最多等多久发送冗余包")
	status := fs.String("status", "127.0.0.1:7070", "状态接口 (HTTP/JSON)，空字符串关闭")
	_ = fs.Parse(args)
	srv, err := tunnel.NewServer(tunnel.ServerConfig{Listen: *listen, Key: readKey(*key, *keyFile), WG: *wg,
		FECTimeout: *fecTimeout})
	if err != nil {
		log.Fatal(err)
	}
	serveStatus(*status, srv.Status)
	log.Fatal(srv.Run())
}

func runClient(args []string) {
	fs := flag.NewFlagSet("client", flag.ExitOnError)
	server := fs.String("server", "", "服务器地址 VPS:端口")
	key := fs.String("key", "", "预共享密钥（建议用 -key-file）")
	keyFile := fs.String("key-file", "", "预共享密钥文件")
	listen := fs.String("listen", "127.0.0.1:51821", "本地 UDP 地址，WireGuard 的 Endpoint 指向这里")
	var paths multiFlag
	fs.Var(&paths, "path", "上行线路，可重复：名称[:dev=网卡,mark=标记,weight=权重]")
	mode := fs.String("mode", "balance", "多线路模式: balance (叠加带宽) | redundant (每个包所有线路都发，最稳)")
	fecS := fs.String("fec", "10,3", "FEC 参数 k,m：每 k 个包加 m 个冗余包，两个方向都生效；0,0 关闭")
	fecTimeout := fs.Duration("fec-timeout", 4*time.Millisecond, "不满 k 个包时最多等多久发送冗余包")
	status := fs.String("status", "127.0.0.1:7071", "状态接口 (HTTP/JSON)，空字符串关闭")
	_ = fs.Parse(args)
	if *server == "" {
		log.Fatal("缺少 -server")
	}
	var specs []tunnel.PathSpec
	for _, p := range paths {
		ps, err := tunnel.ParsePath(p)
		if err != nil {
			log.Fatal(err)
		}
		specs = append(specs, ps)
	}
	md := proto.ModeBalance
	switch *mode {
	case "balance":
	case "redundant":
		md = proto.ModeRedundant
	default:
		log.Fatal("-mode 只能是 balance 或 redundant")
	}
	k, m := parseFEC(*fecS)
	cl, err := tunnel.NewClient(tunnel.ClientConfig{Server: *server, Key: readKey(*key, *keyFile), Listen: *listen,
		Paths: specs, Mode: md, K: k, M: m, FECTimeout: *fecTimeout})
	if err != nil {
		log.Fatal(err)
	}
	serveStatus(*status, cl.Status)
	log.Fatal(cl.Run())
}

func human(n uint64) string {
	f := float64(n)
	for _, u := range []string{"B", "K", "M", "G", "T"} {
		if f < 1024 {
			if u == "B" {
				return fmt.Sprintf("%.0f%s", f, u)
			}
			return fmt.Sprintf("%.1f%s", f, u)
		}
		f /= 1024
	}
	return fmt.Sprintf("%.1fP", f)
}

func fecLine(f tunnel.FECStatus) string {
	return fmt.Sprintf("FEC %d+%d  发送 数据 %d / 冗余 %d   接收 数据 %d / 纠错恢复 %d / 重复 %d / 无法恢复 %d",
		f.K, f.M, f.DataSent, f.ParitySent, f.DataRecv, f.Recovered, f.Duplicate, f.Lost)
}

func runStatus(args []string) {
	fs := flag.NewFlagSet("status", flag.ExitOnError)
	addr := fs.String("addr", "", "状态接口地址 (默认先试客户端 127.0.0.1:7071，再试服务端 127.0.0.1:7070)")
	raw := fs.Bool("json", false, "输出原始 JSON")
	_ = fs.Parse(args)
	addrs := []string{"127.0.0.1:7071", "127.0.0.1:7070"}
	if *addr != "" {
		addrs = []string{*addr}
	}
	var body []byte
	for _, a := range addrs {
		c := http.Client{Timeout: 2 * time.Second}
		resp, err := c.Get("http://" + a + "/")
		if err != nil {
			continue
		}
		body, _ = io.ReadAll(resp.Body)
		resp.Body.Close()
		break
	}
	if body == nil {
		log.Fatal("连不上状态接口，ftun 是否在运行？")
	}
	if *raw {
		os.Stdout.Write(body)
		return
	}
	var probe struct{ Role string }
	_ = json.Unmarshal(body, &probe)
	if probe.Role == "client" {
		var st tunnel.ClientStatus
		_ = json.Unmarshal(body, &st)
		fmt.Printf("客户端  会话 %s  服务器 %s  模式 %s  运行 %ds  WireGuard %s\n\n", st.Session, st.Server, st.Mode,
			st.Uptime, orDash(st.WGPeer))
		fmt.Printf("%-10s %-8s %-6s %9s %7s %10s %10s\n", "线路", "网卡", "状态", "延迟", "丢包", "发送", "接收")
		for _, p := range st.Paths {
			state := "断开"
			if p.Alive {
				state = "正常"
			}
			fmt.Printf("%-10s %-8s %-6s %7.1fms %6.1f%% %10s %10s\n", p.Name, orDash(p.Dev), state, p.RttMs,
				p.Loss*100, human(p.TxBytes), human(p.RxBytes))
		}
		fmt.Println("\n" + fecLine(st.FEC))
		return
	}
	var st tunnel.ServerStatus
	_ = json.Unmarshal(body, &st)
	fmt.Printf("服务端  监听 %s  运行 %ds  会话 %d\n", st.Listen, st.Uptime, len(st.Sessions))
	for _, s := range st.Sessions {
		fmt.Printf("\n会话 %s  模式 %s  运行 %ds  发送 %s  接收 %s\n", s.ID, s.Mode, s.Uptime, human(s.TxBytes),
			human(s.RxBytes))
		for _, p := range s.Paths {
			state := "断开"
			if p.Alive {
				state = "正常"
			}
			fmt.Printf("  路径 %d  %-22s %s  (%dms 前)\n", p.ID, p.Addr, state, p.LastSeen)
		}
		fmt.Println("  " + fecLine(s.FEC))
	}
}

func orDash(s string) string {
	if s == "" {
		return "-"
	}
	return s
}
