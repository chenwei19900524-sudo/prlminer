#!/usr/bin/env python3
"""tcpbench.py sink <ip:port>  |  tcpbench.py send <ip:port> <MB> <timeout_s>  -> prints Mbit/s"""
import socket
import sys
import time

if sys.argv[1] == "sink":
    h, p = sys.argv[2].rsplit(":", 1)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((h, int(p)))
    s.listen(8)
    while True:
        c, _ = s.accept()
        while c.recv(1 << 20):
            pass
        c.sendall(b"k")
        c.close()
else:
    h, p = sys.argv[2].rsplit(":", 1)
    total = int(sys.argv[3]) << 20
    deadline = time.monotonic() + float(sys.argv[4])
    c = socket.create_connection((h, int(p)), timeout=10)
    buf = b"x" * (1 << 16)
    t0 = time.monotonic()
    sent = 0
    try:
        while sent < total and time.monotonic() < deadline:
            sent += c.send(buf)
        c.shutdown(socket.SHUT_WR)
        c.settimeout(max(1.0, deadline - time.monotonic()))
        c.recv(1)
    except OSError:
        pass
    dt = time.monotonic() - t0
    print(f"{sent * 8 / dt / 1e6:8.1f} Mbit/s  ({sent >> 20} MB in {dt:.1f}s)")
