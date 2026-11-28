"""Cross-check core.h against a line-by-line Python port of the official Rust reference miner
(zk-pow/src/v2/mine.rs::try_mine_one + v2/circuit/pearl_noise.rs + v2/api/proof_utils.rs PeriodicPattern).
Hashing uses the official BLAKE3 C library, never pb3.h."""
import ctypes, os, sys, random, struct
import numpy as np

lib = ctypes.CDLL(sys.argv[1])
P = ctypes.c_void_p


def b3(data: bytes, key: bytes | None = None) -> bytes:
    out = ctypes.create_string_buffer(32)
    lib.official_blake3(key, data, ctypes.c_size_t(len(data)), out)
    return out.raw


# ---------------- PeriodicPattern (proof_utils.rs) ----------------
def pattern_from_list(p):
    assert p[0] == 0 and all(a < b for a, b in zip(p, p[1:]))
    p = list(p)
    shape = []
    while len(p) > 1:
        found = False
        for period in range(1, len(p)):
            if len(p) % period == 0:
                s = p[period]
                if all(p[i] + s == p[i + period] for i in range(len(p) - period)):
                    shape.append((s, len(p) // period))
                    p = p[:period]
                    found = True
                    break
        assert found, "not periodic"
    shape.reverse()
    period = shape[-1][0] * shape[-1][1] if shape else 1
    while len(shape) < 3:
        shape.append((period, 1))
    # is_valid: roundtrip through to_bytes/from_bytes
    data, mn = [], 1
    for st, ln in shape:
        data += [st // mn - 1, ln - 1]
        mn = st * ln
    mn, done, back = 1, False, []
    for i in range(3):
        factor, length = 1 + data[2 * i], 1 + data[2 * i + 1]
        if length == 1 or done:
            assert factor == 1 and length == 1, "non-canonical"
            done = True
        elif factor <= 1 and mn != 1:
            raise AssertionError("A single stride must not be broken")
        stride = factor * mn
        back.append((stride, length))
        mn = stride * length
    assert back == shape
    return shape, bytes(data)


def to_list(shape):
    res = [0]
    for st, ln in shape:
        res = [r + i * st for i in range(ln) for r in res]
    return res


def offset_is_valid(shape, off):
    for st, ln in reversed(shape):
        off %= st * ln
        if off >= st:
            return False
    return True


def threads_partition(shape, total):
    period = shape[-1][0] * shape[-1][1]
    assert total % period == 0
    base = to_list(shape)
    return [[o + d for d in base] for o in range(total) if offset_is_valid(shape, o)]


# ---------------- pearl_noise.rs ----------------
def label(s):
    return s + b"\x00" * (32 - len(s))


def get_random_hash(index, seed, key, prepend):
    msg = bytearray(64)
    msg[prepend * 4 : prepend * 4 + 4] = struct.pack("<i", 1 + index)
    msg[32:64] = seed
    return b3(bytes(msg), key)


def uniform(seed, key, rows, cols=128):
    out = np.zeros((rows, cols), np.int8)
    for r in range(rows):
        start = r * cols
        vals = []
        for blk in range(start // 32, -(-(start + cols) // 32)):
            h = get_random_hash(blk, seed, key, 0)
            for kk, byte in enumerate(h):
                idx = blk * 32 + kk
                if start <= idx < start + cols:
                    vals.append((byte & 63) - 32)
        out[r] = vals
    return out


def perm(seed, key, k, rank=128):
    res = []
    for i in range(-(-k // 8)):
        h = get_random_hash(i, seed, key, 1)
        for j in range(8):
            if len(res) == k:
                break
            x = struct.unpack("<I", h[4 * j : 4 * j + 4])[0]
            first = x & (rank - 1)
            second = first ^ (1 + (((rank - 1) * x) >> 32))
            res.append((first, second))
    return res


def main():
    rnd = random.Random(7)
    m, n, k = 128, 128, 1024
    rows_shape, rows_bytes = pattern_from_list([0, 8, 16, 24, 32, 40, 48, 56])
    cols_shape, cols_bytes = pattern_from_list([0, 1, 8, 9, 16, 17, 24, 25, 32, 33, 40, 41, 48, 49, 56, 57])
    print("rows pattern", rows_shape, rows_bytes.hex(), "cols pattern", cols_shape, cols_bytes.hex())

    A = np.array([[rnd.randint(-64, 63) for _ in range(k)] for _ in range(m)], np.int8)
    Bt = np.array([[rnd.randint(-64, 63) for _ in range(k)] for _ in range(n)], np.int8)
    job_key = bytes(rnd.getrandbits(8) for _ in range(32))

    # commitment (mine.rs compute_commitment_hash_with_offsets, dense, Salted)
    raw_a, raw_b = b3(A.tobytes(), job_key), b3(Bt.tobytes(), job_key)
    salt_a, salt_b = b3(b"pearl/cert-v3/noise-seed/A"), b3(b"pearl/cert-v3/noise-seed/B")
    ha = b3(raw_a + struct.pack("<I", m) + bytes(28), salt_a)
    hb = b3(raw_b + struct.pack("<I", n) + bytes(28), salt_b)
    b_seed = b3(job_key + hb)
    a_seed = b3(b_seed + ha)

    ok = True
    ra = ctypes.create_string_buffer(32)
    lib.core_root(job_key, A.tobytes(), ctypes.c_size_t(A.nbytes), ra)
    ok &= ra.raw == raw_a
    cas, cbs = ctypes.create_string_buffer(32), ctypes.create_string_buffer(32)
    lib.core_seeds(job_key, raw_a, raw_b, m, n, 1, cas, cbs)
    ok &= cas.raw == a_seed and cbs.raw == b_seed
    print("roots+seeds", "ok" if ok else "MISMATCH")

    e_al = uniform(label(b"A_tensor"), a_seed, m)
    e_br_t = uniform(label(b"B_tensor"), b_seed, n)
    e_ar_t = perm(label(b"A_tensor"), a_seed, k)
    e_bl = perm(label(b"B_tensor"), b_seed, k)
    noise_a = np.array([[int(row[f]) - int(row[s]) for f, s in e_ar_t] for row in e_al], np.int32)
    noise_bt = np.array([[int(col[f]) - int(col[s]) for f, s in e_bl] for col in e_br_t], np.int32)
    a_noised = A.astype(np.int32) + noise_a
    bt_noised = Bt.astype(np.int32) + noise_bt
    assert a_noised.min() >= -128 and a_noised.max() <= 127

    c_eal = np.zeros((m, 128), np.int8)
    lib.core_uniform(a_seed, 1, ctypes.c_size_t(m), c_eal.ctypes.data_as(P))
    c_pa = np.zeros(2 * k, np.uint8)
    lib.core_perm(a_seed, 1, ctypes.c_size_t(k), c_pa.ctypes.data_as(P))
    c_ebr = np.zeros((n, 128), np.int8)
    lib.core_uniform(b_seed, 0, ctypes.c_size_t(n), c_ebr.ctypes.data_as(P))
    c_pb = np.zeros(2 * k, np.uint8)
    lib.core_perm(b_seed, 0, ctypes.c_size_t(k), c_pb.ctypes.data_as(P))
    ok1 = (c_eal == e_al).all() and (c_ebr == e_br_t).all()
    ok1 &= (c_pa.reshape(-1, 2) == np.array(e_ar_t)).all() and (c_pb.reshape(-1, 2) == np.array(e_bl)).all()
    an = np.zeros((m, k), np.int8)
    bn = np.zeros((n, k), np.int8)
    lib.core_apply(A.ctypes.data_as(P), c_eal.ctypes.data_as(P), c_pa.ctypes.data_as(P), ctypes.c_size_t(m), ctypes.c_size_t(k), an.ctypes.data_as(P))
    lib.core_apply(Bt.ctypes.data_as(P), c_ebr.ctypes.data_as(P), c_pb.ctypes.data_as(P), ctypes.c_size_t(n), ctypes.c_size_t(k), bn.ctypes.data_as(P))
    ok1 &= (an.astype(np.int32) == a_noised).all() and (bn.astype(np.int32) == bt_noised).all()
    print("noise", "ok" if ok1 else "MISMATCH")

    # jackpots over the official partition
    rank = 128
    parts_r, parts_c = threads_partition(rows_shape, m), threads_partition(cols_shape, n)
    print("tiles per dim", len(parts_r), len(parts_c), "-> total", len(parts_r) * len(parts_c), "(expect m*n/128 =", m * n // 128, ")")
    covered = np.zeros((m, n), np.int32)
    ok2, checked = True, 0
    for a_rows in parts_r:
        for b_cols in parts_c:
            covered[np.ix_(a_rows, b_cols)] += 1
            if rnd.random() > 0.15:
                continue
            tile = np.zeros((len(a_rows), len(b_cols)), np.int64)
            jp = [0] * 16
            for ll in range(rank, k + 1, rank):
                tile += a_noised[a_rows, ll - rank : ll].astype(np.int64) @ bt_noised[b_cols, ll - rank : ll].astype(np.int64).T
                x = 0
                for v in tile.flatten():
                    x ^= int(v) & 0xFFFFFFFF
                tid = (ll // rank - 1) % 16
                jp[tid] = (((jp[tid] << 13) | (jp[tid] >> 19)) & 0xFFFFFFFF) ^ x
            want = b3(b"".join(struct.pack("<I", w) for w in jp), a_seed)
            got = ctypes.create_string_buffer(32)
            lib.core_jackpot_hash(an.ctypes.data_as(P), bn.ctypes.data_as(P), ctypes.c_size_t(k), a_rows[0], b_cols[0], a_seed, got)
            ok2 &= got.raw == want
            checked += 1
    print("partition covers every C entry exactly once:", bool((covered == 1).all()))
    print(f"jackpot hashes ({checked} tiles)", "ok" if ok2 else "MISMATCH")
    allok = ok and ok1 and ok2 and (covered == 1).all()
    print("ALL PASSED" if allok else "FAILED")
    sys.exit(0 if allok else 1)


main()
