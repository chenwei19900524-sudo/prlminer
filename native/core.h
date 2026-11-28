// core.h — host-side protocol logic for Pearl (cert v2/v3 dense, Int7xInt7->Int32).
// Mirrors zk-pow/src/v2/mine.rs, v2/circuit/pearl_noise.rs and v2/api/seed.rs from
// https://github.com/pearl-research-labs/pearl (ISC licensed).
#pragma once
#include <stdint.h>
#include <string.h>
#include <vector>
#include "pb3.h"

namespace prl {

// Fixed tile geometry of this miner (matches the register layout of the sm_86 kernel):
// rows pattern {0,8,...,56}  (stride 8, len 8)        -> h = 8
// cols pattern {0,1,8,9,...,56,57} ((1,2),(8,8))       -> w = 16      h*w = 128
static const int RANK = 128;
static const int ROWS_LIST[8] = {0, 8, 16, 24, 32, 40, 48, 56};
static const int COLS_LIST[16] = {0, 1, 8, 9, 16, 17, 24, 25, 32, 33, 40, 41, 48, 49, 56, 57};
static const int PATTERN_PERIOD = 64;
static const int NONCE_ELEMS = 11;  // nonce stored in Bt[0][0..11), 6 bits per element

static const uint8_t SEED_SALT_A[32] = {0x82, 0x49, 0x40, 0x6c, 0xa0, 0xed, 0x15, 0x16, 0x96, 0x16, 0xf6,
                                        0x92, 0xfc, 0xf0, 0x76, 0xf8, 0x92, 0xdb, 0xdb, 0x2a, 0x70, 0x23,
                                        0xb8, 0x52, 0xf0, 0xd4, 0x77, 0x19, 0xc3, 0x90, 0x01, 0x7b};
static const uint8_t SEED_SALT_B[32] = {0x11, 0x30, 0x06, 0x32, 0xec, 0x63, 0x01, 0xca, 0x2b, 0xe2, 0xaf,
                                        0x71, 0x8b, 0x3f, 0x4d, 0x4f, 0x1a, 0xe9, 0xc6, 0x39, 0x88, 0xe8,
                                        0xcc, 0x04, 0x48, 0x44, 0x30, 0x1d, 0x71, 0xb8, 0x9a, 0xa9};

inline void key_words(const uint8_t key[32], uint32_t w[8]) { pb3_bytes_to_words(key, w, 8); }

inline void hash_keyed64(const uint8_t key[32], const uint8_t msg[64], uint8_t out[32]) {
  uint32_t kw[8];
  key_words(key, kw);
  pb3_hash_small(kw, msg, 64, out);
}
inline void hash_unkeyed64(const uint8_t msg[64], uint8_t out[32]) { pb3_hash_small(nullptr, msg, 64, out); }

// ---- seeds (zk-pow v2 mine.rs::compute_commitment_hash_with_offsets, dense case) ----
inline void bind_root(const uint8_t root[32], uint32_t dim, const uint8_t salt[32], uint8_t out[32]) {
  uint8_t msg[64] = {0};
  memcpy(msg, root, 32);
  pb3_store32(msg + 32, dim);
  hash_keyed64(salt, msg, out);
}

inline void derive_seeds(const uint8_t job_key[32], const uint8_t raw_hash_a[32], const uint8_t raw_hash_b[32],
                         uint32_t m, uint32_t n, bool salted, uint8_t a_seed[32], uint8_t b_seed[32]) {
  uint8_t ha[32], hb[32];
  if (salted) {
    bind_root(raw_hash_a, m, SEED_SALT_A, ha);
    bind_root(raw_hash_b, n, SEED_SALT_B, hb);
  } else {
    memcpy(ha, raw_hash_a, 32);
    memcpy(hb, raw_hash_b, 32);
  }
  uint8_t msg[64];
  memcpy(msg, job_key, 32);
  memcpy(msg + 32, hb, 32);
  hash_unkeyed64(msg, b_seed);
  memcpy(msg, b_seed, 32);
  memcpy(msg + 32, ha, 32);
  hash_unkeyed64(msg, a_seed);
}

// ---- BLAKE3 keyed tree over a power-of-two number of chunks, with fast leaf-0 updates ----
struct Tree {
  uint32_t key[8];
  int levels = 0;                                 // number of levels below root (leaf level = 0)
  std::vector<std::vector<uint32_t>> lv;          // lv[j] holds (N >> j) CVs * 8 words
  uint8_t root[32];

  void init_from_leaves(const uint8_t job_key[32], const uint32_t* leaf_cvs, size_t nleaves) {
    key_words(job_key, key);
    levels = 0;
    while ((size_t(1) << levels) < nleaves) levels++;
    lv.assign(levels, {});
    lv[0].assign(leaf_cvs, leaf_cvs + nleaves * 8);
    for (int j = 1; j < levels; j++) {
      size_t cnt = nleaves >> j;
      lv[j].resize(cnt * 8);
      for (size_t i = 0; i < cnt; i++)
        pb3_parent(key, PB3_KEYED, &lv[j - 1][16 * i], &lv[j - 1][16 * i + 8], 0, &lv[j][8 * i]);
    }
    compute_root();
  }
  void compute_root() {
    uint32_t r[8];
    pb3_parent(key, PB3_KEYED, &lv[levels - 1][0], &lv[levels - 1][8], 1, r);
    pb3_words_to_bytes(r, root, 8);
  }
  // Recompute leaf 0 from new chunk bytes and refresh the path to the root.
  void update_leaf0(const uint8_t chunk[PB3_CHUNK_LEN]) {
    pb3_chunk_cv(key, PB3_KEYED, chunk, 0, &lv[0][0]);
    for (int j = 1; j < levels; j++) pb3_parent(key, PB3_KEYED, &lv[j - 1][0], &lv[j - 1][8], 0, &lv[j][0]);
    compute_root();
  }
};

inline bool is_pow2(uint64_t x) { return x && !(x & (x - 1)); }

// Full keyed hash of chunk-aligned data with a power-of-two chunk count >= 2 (CPU, slow path).
inline void tree_root_cpu(const uint8_t job_key[32], const uint8_t* data, size_t len, uint8_t out[32]) {
  size_t n = len / PB3_CHUNK_LEN;
  uint32_t kw[8];
  key_words(job_key, kw);
  std::vector<uint32_t> cvs(n * 8);
  for (size_t c = 0; c < n; c++) pb3_chunk_cv(kw, PB3_KEYED, data + c * PB3_CHUNK_LEN, c, &cvs[8 * c]);
  Tree t;
  t.init_from_leaves(job_key, cvs.data(), n);
  memcpy(out, t.root, 32);
}

// ---- nonce encoding into Bt[0][0..11) (values in [-32,31]) ----
inline void encode_nonce(uint64_t nonce, int8_t* dst) {
  for (int i = 0; i < NONCE_ELEMS; i++) dst[i] = (int8_t)((int)((nonce >> (6 * i)) & 63) - 32);
}

// ---- noise (pearl_noise.rs) ----
static const uint8_t SEED_LABEL_A[32] = {'A', '_', 't', 'e', 'n', 's', 'o', 'r'};
static const uint8_t SEED_LABEL_B[32] = {'B', '_', 't', 'e', 'n', 's', 'o', 'r'};

inline void noise_hash(uint32_t index, const uint8_t label[32], const uint32_t kw[8], int prepend, uint32_t out[8]) {
  uint32_t msg[16] = {0};
  msg[prepend] = 1u + index;
  pb3_bytes_to_words(label, msg + 8, 8);
  pb3_hash64_words(kw, msg, out);
}

// Uniform matrix row-major rows x 128, values (byte & 63) - 32.
inline void uniform_matrix(const uint8_t key[32], const uint8_t label[32], size_t rows, int8_t* out) {
  uint32_t kw[8], h[8];
  key_words(key, kw);
  size_t nh = rows * RANK / 32;
  for (size_t b = 0; b < nh; b++) {
    noise_hash((uint32_t)b, label, kw, 0, h);
    uint8_t bytes[32];
    pb3_words_to_bytes(h, bytes, 8);
    for (int j = 0; j < 32; j++) out[b * 32 + j] = (int8_t)((bytes[j] & 63) - 32);
  }
}

inline uint32_t mul_hi_u32(uint32_t a, uint32_t b) { return (uint32_t)(((uint64_t)a * b) >> 32); }

// Permutation pairs for k lines: out[2l] = first, out[2l+1] = second.
inline void perm_pairs(const uint8_t key[32], const uint8_t label[32], size_t k, uint8_t* out) {
  uint32_t kw[8], h[8];
  key_words(key, kw);
  for (size_t i = 0; i < k / 8; i++) {
    noise_hash((uint32_t)i, label, kw, 1, h);
    for (int j = 0; j < 8; j++) {
      uint32_t x = h[j];
      uint32_t first = x & (RANK - 1);
      uint32_t second = first ^ (1u + mul_hi_u32(RANK - 1, x));
      out[2 * (8 * i + j)] = (uint8_t)first;
      out[2 * (8 * i + j) + 1] = (uint8_t)second;
    }
  }
}

// noised row = row + E[perm.first] - E[perm.second]
inline void apply_noise_row(const int8_t* row, const int8_t* erow, const uint8_t* perm, size_t k, int8_t* out) {
  for (size_t l = 0; l < k; l++) out[l] = (int8_t)(row[l] + erow[perm[2 * l]] - erow[perm[2 * l + 1]]);
}

// Jackpot of one tile (mine.rs::try_mine_one inner loop) using pre-noised rows.
// an: m x k row-major, bn: n x k row-major (B^T).
inline void jackpot_words(const int8_t* an, const int8_t* bn, size_t k, uint32_t t_rows, uint32_t t_cols,
                          uint32_t jp[16]) {
  int32_t acc[8][16];
  memset(acc, 0, sizeof(acc));
  for (int i = 0; i < 16; i++) jp[i] = 0;
  for (size_t ll = RANK; ll <= k; ll += RANK) {
    for (int u = 0; u < 8; u++) {
      const int8_t* ar = an + (size_t)(t_rows + ROWS_LIST[u]) * k;
      for (int v = 0; v < 16; v++) {
        const int8_t* br = bn + (size_t)(t_cols + COLS_LIST[v]) * k;
        int32_t s = acc[u][v];
        for (size_t l = ll - RANK; l < ll; l++) s += (int32_t)ar[l] * (int32_t)br[l];
        acc[u][v] = s;
      }
    }
    uint32_t x = 0;
    for (int u = 0; u < 8; u++)
      for (int v = 0; v < 16; v++) x ^= (uint32_t)acc[u][v];
    size_t tid = (ll / RANK - 1) % 16;
    jp[tid] = ((jp[tid] << 13) | (jp[tid] >> 19)) ^ x;
  }
}

inline void jackpot_hash(const uint32_t jp[16], const uint8_t a_seed[32], uint8_t out[32]) {
  uint32_t kw[8], o[8];
  key_words(a_seed, kw);
  pb3_hash64_words(kw, jp, o);
  pb3_words_to_bytes(o, out, 8);
}

// little-endian 256-bit compare: h <= t
inline bool le256_leq(const uint8_t h[32], const uint8_t t[32]) {
  for (int i = 31; i >= 0; i--) {
    if (h[i] < t[i]) return true;
    if (h[i] > t[i]) return false;
  }
  return true;
}

}  // namespace prl
