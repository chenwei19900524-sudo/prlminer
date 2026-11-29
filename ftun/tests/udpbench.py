#!/usr/bin/env python3
"""udpbench.py echo <addr:port>  |  udpbench.py send <addr:port> <count> <pps> <size>
send: prints delivered%, p50/p99 RTT for an echo round trip."""
import socket
import struct
import sys
import threading
import time


def echo(addr):
    h, p = addr.rsplit(":", 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((h, int(p)))
    while True:
        b, a = s.recvfrom(65535)
        try:
            s.sendto(b, a)
        except PermissionError:  # dropped by the loss emulator
            pass


def send(addr, count, pps, size):
    h, p = addr.rsplit(":", 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect((h, int(p)))
    s.settimeout(0.2)
    sent_at, rtts = {}, {}
    done = threading.Event()

    def rx():
        while not done.is_set():
            try:
                b = s.recv(65535)
            except (socket.timeout, ConnectionRefusedError):
                continue
            i = struct.unpack("!I", b[:4])[0]
            if i in sent_at and i not in rtts:
                rtts[i] = time.monotonic() - sent_at[i]

    t = threading.Thread(target=rx, daemon=True)
    t.start()
    pad = b"x" * max(0, size - 4)
    gap = 1.0 / pps
    t0 = time.monotonic()
    for i in range(count):
        sent_at[i] = time.monotonic()
        try:
            s.send(struct.pack("!I", i) + pad)
        except (ConnectionRefusedError, PermissionError):
            pass
        nxt = t0 + (i + 1) * gap
        d = nxt - time.monotonic()
        if d > 0:
            time.sleep(d)
    time.sleep(1.5)
    done.set()
    r = sorted(rtts.values())
    pct = lambda q: r[min(len(r) - 1, int(q * len(r)))] * 1000 if r else float("nan")
    print(f"delivered {100 * len(r) / count:6.2f}%  rtt p50 {pct(.5):6.1f}ms  p99 {pct(.99):6.1f}ms")


if __name__ == "__main__":
    if sys.argv[1] == "echo":
        echo(sys.argv[2])
    else:
        send(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))
