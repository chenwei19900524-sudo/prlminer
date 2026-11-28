// Host tests: pb3/core.h vs the official BLAKE3 C library + consensus pinned vectors.
#include <stdio.h>
#include <stdlib.h>
#include <random>
#include "../core.h"
extern "C" {
#include "../third_party/blake3/blake3.h"
}

static int fails = 0;
#define CHECK(c, msg) do { if (!(c)) { printf("FAIL: %s\n", msg); fails++; } else printf("ok: %s\n", msg); } while (0)

static void ref_keyed(const uint8_t key[32], const uint8_t* d, size_t n, uint8_t out[32]) {
  blake3_hasher h;
  blake3_hasher_init_keyed(&h, key);
  blake3_hasher_update(&h, d, n);
  blake3_hasher_finalize(&h, out, 32);
}
static void ref_plain(const uint8_t* d, size_t n, uint8_t out[32]) {
  blake3_hasher h;
  blake3_hasher_init(&h);
  blake3_hasher_update(&h, d, n);
  blake3_hasher_finalize(&h, out, 32);
}

int main() {
  std::mt19937_64 rng(1);
  uint8_t key[32];
  for (auto& b : key) b = rng();

  // 1) small hashes, keyed and unkeyed, all lengths 0..64
  bool ok = true;
  for (int len = 0; len <= 64; len++) {
    uint8_t msg[64], a[32], b[32];
    for (int i = 0; i < len; i++) msg[i] = rng();
    uint32_t kw[8];
    prl::key_words(key, kw);
    pb3_hash_small(kw, msg, len, a);
    ref_keyed(key, msg, len, b);
    ok &= !memcmp(a, b, 32);
    pb3_hash_small(nullptr, msg, len, a);
    ref_plain(msg, len, b);
    ok &= !memcmp(a, b, 32);
  }
  CHECK(ok, "single-block keyed/unkeyed hashes match official BLAKE3");

  // 2) tree root for power-of-two chunk counts, and incremental leaf-0 updates
  ok = true;
  for (int chunks : {2, 4, 64, 1024}) {
    std::vector<uint8_t> d(chunks * 1024);
    for (auto& x : d) x = rng();
    uint8_t a[32], b[32];
    prl::tree_root_cpu(key, d.data(), d.size(), a);
    ref_keyed(key, d.data(), d.size(), b);
    ok &= !memcmp(a, b, 32);

    uint32_t kw[8];
    prl::key_words(key, kw);
    std::vector<uint32_t> cvs(chunks * 8);
    for (int c = 0; c < chunks; c++) pb3_chunk_cv(kw, PB3_KEYED, d.data() + 1024 * c, c, &cvs[8 * c]);
    prl::Tree t;
    t.init_from_leaves(key, cvs.data(), chunks);
    for (int it = 0; it < 5; it++) {
      prl::encode_nonce(rng(), (int8_t*)d.data());
      t.update_leaf0(d.data());
      ref_keyed(key, d.data(), d.size(), b);
      ok &= !memcmp(t.root, b, 32);
    }
  }
  CHECK(ok, "keyed tree root + incremental leaf-0 update match official BLAKE3");

  // 3) seed salts are blake3 of context strings
  uint8_t s[32];
  ref_plain((const uint8_t*)"pearl/cert-v3/noise-seed/A", 26, s);
  CHECK(!memcmp(s, prl::SEED_SALT_A, 32), "SEED_SALT_A");
  ref_plain((const uint8_t*)"pearl/cert-v3/noise-seed/B", 26, s);
  CHECK(!memcmp(s, prl::SEED_SALT_B, 32), "SEED_SALT_B");

  // 4) consensus pinned vectors from zk-pow/src/v2/api/seed.rs (m=192, n=320)
  uint8_t jk[32], ha[32], hb[32], as[32], bs[32];
  memset(jk, 0x11, 32); memset(ha, 0xAA, 32); memset(hb, 0xBB, 32);
  const uint8_t legacy_b[32] = {0xad,0xd6,0xf7,0xea,0x5f,0xee,0xbf,0x89,0xc8,0xa7,0x7e,0x2e,0xbf,0xa0,0xd8,0x24,0x42,0xe7,0xdb,0xb0,0x04,0x6d,0xbd,0x48,0x97,0x18,0x61,0xd1,0x2f,0xcb,0x01,0x77};
  const uint8_t legacy_a[32] = {0x48,0x3b,0x07,0xb6,0xf7,0x31,0x05,0x03,0x0b,0x94,0x82,0x25,0x5f,0x37,0x72,0x3f,0x3f,0xed,0x69,0xae,0x91,0x67,0x24,0xee,0x82,0x91,0x84,0x8b,0x8c,0x28,0x79,0x4b};
  const uint8_t salted_b[32] = {0x60,0xed,0x9b,0x73,0xc5,0xa9,0x59,0x9b,0x20,0x0b,0x6c,0xd5,0x63,0xe7,0xf0,0xd5,0xd9,0xa6,0x7d,0x24,0x02,0xd8,0x5f,0xd4,0xef,0x96,0x6c,0x58,0x00,0x80,0xd0,0xe5};
  const uint8_t salted_a[32] = {0x30,0x17,0x84,0x16,0x80,0x05,0xec,0x83,0x3a,0xb0,0xaa,0x60,0x00,0x6f,0x7f,0xe7,0xfa,0xaa,0x95,0x30,0x7d,0x8c,0x1f,0xc6,0x81,0x9b,0x2f,0xfd,0xd7,0x17,0xec,0xcf};
  prl::derive_seeds(jk, ha, hb, 192, 320, false, as, bs);
  CHECK(!memcmp(bs, legacy_b, 32) && !memcmp(as, legacy_a, 32), "legacy (V2) seed pinned vector");
  prl::derive_seeds(jk, ha, hb, 192, 320, true, as, bs);
  CHECK(!memcmp(bs, salted_b, 32) && !memcmp(as, salted_a, 32), "salted (V3) seed pinned vector");

  printf(fails ? "\n%d FAILED\n" : "\nALL PASSED\n", fails);
  return fails != 0;
}
