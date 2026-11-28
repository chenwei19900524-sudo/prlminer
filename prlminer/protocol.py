"""Pearl protocol pieces needed by the miner (cert v2/v3, dense Int7xInt7->Int32).

Source of truth: https://github.com/pearl-research-labs/pearl (zk-pow/src/v2). Everything here is
re-checked at startup against the official `pearl_mining` bindings when they are installed.
"""
from __future__ import annotations

import struct

RANK = 128
ROWS_LIST = [0, 8, 16, 24, 32, 40, 48, 56]
COLS_LIST = [0, 1, 8, 9, 16, 17, 24, 25, 32, 33, 40, 41, 48, 49, 56, 57]
# PeriodicPattern.to_bytes() of the lists above (checked in tests against a port of from_list)
ROWS_PATTERN_BYTES = bytes.fromhex("070700000000")
COLS_PATTERN_BYTES = bytes.fromhex("000103070000")
TILE_SIZE = len(ROWS_LIST) * len(COLS_LIST)  # 128
NONCE_ELEMS = 11
U256_MAX = (1 << 256) - 1
MMA_INT7 = 0


def mining_config_bytes(k: int) -> bytes:
    """MiningConfiguration::to_bytes (52 bytes): k u32, rank u16, mma u16, rows(6), cols(6), 32 reserved."""
    return struct.pack("<IHH", k, RANK, MMA_INT7) + ROWS_PATTERN_BYTES + COLS_PATTERN_BYTES + bytes(32)


def job_key(blake3_fn, incomplete_header: bytes, k: int) -> bytes:
    return blake3_fn(incomplete_header + mining_config_bytes(k))


def adjusted_target(target: int, k: int) -> int:
    """Rank-penalized share bound for this config (= MiningJob.adjust_target / penalized_target_bound).
    factor = tile_size * (dot_product_length / rank) * PENALTY_BASE_RANK; saturates like consensus."""
    dot = k - k % RANK
    factor = TILE_SIZE * (dot // RANK) * 128
    if target > U256_MAX // factor:
        return U256_MAX
    return target * factor


def encode_nonce(nonce: int) -> bytes:
    return bytes((((nonce >> (6 * i)) & 63) - 32) & 0xFF for i in range(NONCE_ELEMS))


def target_to_compact(target: int) -> int:
    """Bitcoin-style compact encoding (same as the node's BigToCompact)."""
    if target == 0:
        return 0
    size = (target.bit_length() + 7) // 8
    if size <= 3:
        mantissa = target << (8 * (3 - size))
    else:
        mantissa = target >> (8 * (size - 3))
    if mantissa & 0x00800000:
        mantissa >>= 8
        size += 1
    return (size << 24) | (mantissa & 0x007FFFFF)


def tile_rows(t_rows: int) -> list[int]:
    return [t_rows + r for r in ROWS_LIST]


def tile_cols(t_cols: int) -> list[int]:
    return [t_cols + c for c in COLS_LIST]


def official_config(k: int):
    """The same configuration built with the official bindings (for cross-checks)."""
    from pearl_mining import MiningConfiguration, MMAType, PeriodicPattern

    return MiningConfiguration(
        common_dim=k,
        rank=RANK,
        mma_type=MMAType.Int7xInt7ToInt32,
        rows_pattern=PeriodicPattern.from_list(ROWS_LIST),
        cols_pattern=PeriodicPattern.from_list(COLS_LIST),
        moe=None,
    )
