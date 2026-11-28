// pb3.h — minimal BLAKE3 primitives usable from both host (gcc/nvcc) and device (CUDA).
// Only what the miner needs: compress, single-block hash, chunk chaining value, parent node.
// Spec: https://github.com/BLAKE3-team/BLAKE3-specs
#pragma once
#include <stdint.h>
#include <string.h>

#ifdef __CUDACC__
#define PB3_HD __host__ __device__ __forceinline__
#else
#define PB3_HD static inline
#endif

#define PB3_CHUNK_START 1u
#define PB3_CHUNK_END 2u
#define PB3_PARENT 4u
#define PB3_ROOT 8u
#define PB3_KEYED 16u
#define PB3_CHUNK_LEN 1024
#define PB3_BLOCK_LEN 64

PB3_HD uint32_t pb3_iv(int i) {
  const uint32_t IV[8] = {0x6A09E667u, 0xBB67AE85u, 0x3C6EF372u, 0xA54FF53Au,
                          0x510E527Fu, 0x9B05688Cu, 0x1F83D9ABu, 0x5BE0CD19u};
  return IV[i];
}

PB3_HD uint32_t pb3_rotr(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }

#define PB3_G(a, b, c, d, x, y)        \
  do {                                 \
    s[a] = s[a] + s[b] + (x);          \
    s[d] = pb3_rotr(s[d] ^ s[a], 16);  \
    s[c] = s[c] + s[d];                \
    s[b] = pb3_rotr(s[b] ^ s[c], 12);  \
    s[a] = s[a] + s[b] + (y);          \
    s[d] = pb3_rotr(s[d] ^ s[a], 8);   \
    s[c] = s[c] + s[d];                \
    s[b] = pb3_rotr(s[b] ^ s[c], 7);   \
  } while (0)

// Compress one block. cv: 8 words in, out: 8 words (cv-out = s[i]^s[i+8]).
PB3_HD void pb3_compress(const uint32_t cv[8], const uint32_t blk[16], uint64_t counter,
                         uint32_t block_len, uint32_t flags, uint32_t out[8]) {
  uint32_t s[16];
  uint32_t m[16];
#pragma unroll
  for (int i = 0; i < 16; i++) m[i] = blk[i];
#pragma unroll
  for (int i = 0; i < 8; i++) s[i] = cv[i];
  s[8] = pb3_iv(0); s[9] = pb3_iv(1); s[10] = pb3_iv(2); s[11] = pb3_iv(3);
  s[12] = (uint32_t)counter; s[13] = (uint32_t)(counter >> 32);
  s[14] = block_len; s[15] = flags;
#pragma unroll
  for (int r = 0; r < 7; r++) {
    PB3_G(0, 4, 8, 12, m[0], m[1]);
    PB3_G(1, 5, 9, 13, m[2], m[3]);
    PB3_G(2, 6, 10, 14, m[4], m[5]);
    PB3_G(3, 7, 11, 15, m[6], m[7]);
    PB3_G(0, 5, 10, 15, m[8], m[9]);
    PB3_G(1, 6, 11, 12, m[10], m[11]);
    PB3_G(2, 7, 8, 13, m[12], m[13]);
    PB3_G(3, 4, 9, 14, m[14], m[15]);
    if (r < 6) {  // message permutation [2,6,3,10,7,0,4,13,1,11,12,5,9,14,15,8]
      uint32_t t[16];
      t[0] = m[2]; t[1] = m[6]; t[2] = m[3]; t[3] = m[10];
      t[4] = m[7]; t[5] = m[0]; t[6] = m[4]; t[7] = m[13];
      t[8] = m[1]; t[9] = m[11]; t[10] = m[12]; t[11] = m[5];
      t[12] = m[9]; t[13] = m[14]; t[14] = m[15]; t[15] = m[8];
#pragma unroll
      for (int i = 0; i < 16; i++) m[i] = t[i];
    }
  }
#pragma unroll
  for (int i = 0; i < 8; i++) out[i] = s[i] ^ s[i + 8];
}

PB3_HD uint32_t pb3_load32(const uint8_t* p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
PB3_HD void pb3_store32(uint8_t* p, uint32_t w) {
  p[0] = (uint8_t)w; p[1] = (uint8_t)(w >> 8); p[2] = (uint8_t)(w >> 16); p[3] = (uint8_t)(w >> 24);
}
PB3_HD void pb3_bytes_to_words(const uint8_t* b, uint32_t* w, int nwords) {
  for (int i = 0; i < nwords; i++) w[i] = pb3_load32(b + 4 * i);
}
PB3_HD void pb3_words_to_bytes(const uint32_t* w, uint8_t* b, int nwords) {
  for (int i = 0; i < nwords; i++) pb3_store32(b + 4 * i, w[i]);
}

// Hash a message of at most 64 bytes (one block, one chunk). key_words==NULL -> unkeyed.
PB3_HD void pb3_hash_small(const uint32_t* key_words, const uint8_t* msg, uint32_t len, uint8_t out32[32]) {
  uint32_t cv[8], blk[16], o[8];
  uint32_t flags = PB3_CHUNK_START | PB3_CHUNK_END | PB3_ROOT;
  if (key_words) {
    for (int i = 0; i < 8; i++) cv[i] = key_words[i];
    flags |= PB3_KEYED;
  } else {
    for (int i = 0; i < 8; i++) cv[i] = pb3_iv(i);
  }
  uint8_t buf[64];
  for (uint32_t i = 0; i < 64; i++) buf[i] = i < len ? msg[i] : 0;
  pb3_bytes_to_words(buf, blk, 16);
  pb3_compress(cv, blk, 0, len, flags, o);
  pb3_words_to_bytes(o, out32, 8);
}

// Same, but message is given as 16 words and the output as 8 words (fast path, len==64).
PB3_HD void pb3_hash64_words(const uint32_t key_words[8], const uint32_t msg[16], uint32_t out[8]) {
  pb3_compress(key_words, msg, 0, 64, PB3_CHUNK_START | PB3_CHUNK_END | PB3_ROOT | PB3_KEYED, out);
}

// Chaining value of a full (1024-byte) non-root chunk.
PB3_HD void pb3_chunk_cv(const uint32_t key_words[8], uint32_t base_flags, const uint8_t* chunk,
                         uint64_t chunk_counter, uint32_t out[8]) {
  uint32_t cv[8], blk[16];
  for (int i = 0; i < 8; i++) cv[i] = key_words[i];
  for (int b = 0; b < 16; b++) {
    pb3_bytes_to_words(chunk + 64 * b, blk, 16);
    uint32_t f = base_flags | (b == 0 ? PB3_CHUNK_START : 0) | (b == 15 ? PB3_CHUNK_END : 0);
    pb3_compress(cv, blk, chunk_counter, 64, f, cv);
  }
  for (int i = 0; i < 8; i++) out[i] = cv[i];
}

// Parent node: left||right children CVs. root!=0 for the final root node.
PB3_HD void pb3_parent(const uint32_t key_words[8], uint32_t base_flags, const uint32_t left[8],
                       const uint32_t right[8], int root, uint32_t out[8]) {
  uint32_t blk[16];
  for (int i = 0; i < 8; i++) { blk[i] = left[i]; blk[i + 8] = right[i]; }
  pb3_compress(key_words, blk, 0, 64, base_flags | PB3_PARENT | (root ? PB3_ROOT : 0), out);
}
