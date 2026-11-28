// C ABI over core.h + official BLAKE3, for tests/test_vs_rust_port.py
#include "../core.h"
extern "C" {
#include "../third_party/blake3/blake3.h"

void official_blake3(const uint8_t* key, const uint8_t* d, size_t n, uint8_t* out) {
  blake3_hasher h;
  if (key) blake3_hasher_init_keyed(&h, key); else blake3_hasher_init(&h);
  blake3_hasher_update(&h, d, n);
  blake3_hasher_finalize(&h, out, 32);
}
void core_uniform(const uint8_t* key, int isA, size_t rows, int8_t* out) {
  prl::uniform_matrix(key, isA ? prl::SEED_LABEL_A : prl::SEED_LABEL_B, rows, out);
}
void core_perm(const uint8_t* key, int isA, size_t k, uint8_t* out) {
  prl::perm_pairs(key, isA ? prl::SEED_LABEL_A : prl::SEED_LABEL_B, k, out);
}
void core_apply(const int8_t* X, const int8_t* E, const uint8_t* P, size_t rows, size_t k, int8_t* out) {
  for (size_t r = 0; r < rows; r++) prl::apply_noise_row(X + r * k, E + r * 128, P, k, out + r * k);
}
void core_jackpot_hash(const int8_t* an, const int8_t* bn, size_t k, uint32_t tr, uint32_t tc, const uint8_t* a_seed,
                       uint8_t* out) {
  uint32_t jp[16];
  prl::jackpot_words(an, bn, k, tr, tc, jp);
  prl::jackpot_hash(jp, a_seed, out);
}
void core_seeds(const uint8_t* jk, const uint8_t* ra, const uint8_t* rb, uint32_t m, uint32_t n, int salted,
                uint8_t* as, uint8_t* bs) {
  prl::derive_seeds(jk, ra, rb, m, n, salted, as, bs);
}
void core_root(const uint8_t* key, const uint8_t* d, size_t n, uint8_t* out) { prl::tree_root_cpu(key, d, n, out); }
}
