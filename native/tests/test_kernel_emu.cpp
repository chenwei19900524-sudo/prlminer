// CPU emulation of the GEMM+jackpot kernel's data flow (cp.async swizzled stores, ldmatrix.x4,
// mma.m16n8k32.s8 fragment layouts per the PTX ISA, transcript folding) using the exact index
// helpers of layout.h, checked tile-by-tile against the reference jackpot of core.h.
#include <stdio.h>
#include <random>
#include <vector>
#include "../core.h"
#include "../layout.h"

using namespace ly;

static uint32_t ldsm_word(const uint8_t* smem, const uint32_t addr[32], int mat, int lane) {
  uint32_t a = addr[8 * mat + lane / 4] + 4 * (lane % 4);
  return pb3_load32(smem + a);
}

// mma.m16n8k32.row.col.s32.s8.s8.s32, operands given as per-lane fragments
static void mma_emu(int acc[32][4], const uint32_t af[32][4], const uint32_t bf[32][2]) {
  int8_t A[16][32], B[32][8];
  for (int L = 0; L < 32; L++) {
    int g = L >> 2, t = L & 3;
    for (int b = 0; b < 4; b++) {
      A[g][4 * t + b] = (int8_t)(af[L][0] >> (8 * b));
      A[g + 8][4 * t + b] = (int8_t)(af[L][1] >> (8 * b));
      A[g][16 + 4 * t + b] = (int8_t)(af[L][2] >> (8 * b));
      A[g + 8][16 + 4 * t + b] = (int8_t)(af[L][3] >> (8 * b));
      B[4 * t + b][g] = (int8_t)(bf[L][0] >> (8 * b));
      B[16 + 4 * t + b][g] = (int8_t)(bf[L][1] >> (8 * b));
    }
  }
  for (int L = 0; L < 32; L++) {
    int g = L >> 2, t = L & 3;
    int rr[4] = {g, g, g + 8, g + 8}, cc[4] = {2 * t, 2 * t + 1, 2 * t, 2 * t + 1};
    for (int e = 0; e < 4; e++) {
      int s = 0;
      for (int k = 0; k < 32; k++) s += (int)A[rr[e]][k] * (int)B[k][cc[e]];
      acc[L][e] += s;
    }
  }
}

int main() {
  const int M = 256, N = 512, K = 1024;
  std::mt19937 rng(99);
  std::vector<int8_t> An((size_t)M * K), Bn((size_t)N * K);
  for (auto& x : An) x = (int8_t)((int)(rng() % 255) - 127);
  for (auto& x : Bn) x = (int8_t)((int)(rng() % 255) - 127);
  uint8_t seed[32];
  for (auto& b : seed) b = rng();
  uint32_t kw[8];
  pb3_bytes_to_words(seed, kw, 8);

  const int TM = M / BM, TN = N / BN, KT = K / BK;
  std::vector<int> covered((size_t)M * N, 0);
  std::vector<char> seen_block(TM * TN, 0);
  int bad = 0, tiles = 0, bad_origin = 0;
  std::vector<uint8_t> sA(BM * BK), sB(BN * BK);

  for (int pid = 0; pid < TM * TN; pid++) {
    int bm, bn;
    raster(pid, TM, TN, bm, bn);
    if (bm < 0 || bm >= TM || bn < 0 || bn >= TN || seen_block[bm * TN + bn]) { printf("raster bug pid=%d\n", pid); return 1; }
    seen_block[bm * TN + bn] = 1;
    // per thread state
    static int acc[THREADS / 32][4][8][32][4];
    static uint32_t jp[THREADS / 32][32][16];
    memset(acc, 0, sizeof acc);
    memset(jp, 0, sizeof jp);
    for (int kt = 0; kt < KT; kt++) {
      memset(sA.data(), 0xEE, sA.size());
      memset(sB.data(), 0xEE, sB.size());
      for (int tid = 0; tid < THREADS; tid++) {
        for (int i = 0; i < 2; i++) {
          int c = tid + i * THREADS, row = ld_row(c), ch = ld_chunk(c);
          memcpy(&sA[swz(row, ch)], &An[(size_t)(bm * BM + row) * K + kt * BK + ch * 16], 16);
        }
        for (int i = 0; i < 4; i++) {
          int c = tid + i * THREADS, row = ld_row(c), ch = ld_chunk(c);
          memcpy(&sB[swz(row, ch)], &Bn[(size_t)(bn * BN + row) * K + kt * BK + ch * 16], 16);
        }
      }
      for (int warp = 0; warp < THREADS / 32; warp++) {
        for (int ks = 0; ks < 2; ks++) {
          uint32_t af[4][32][4], bf[8][32][2];
          for (int i = 0; i < 4; i++) {
            uint32_t addr[32];
            for (int l = 0; l < 32; l++) addr[l] = swz(a_row(warp, i, l), a_chunk(ks, l));
            for (int l = 0; l < 32; l++)
              for (int r = 0; r < 4; r++) af[i][l][r] = ldsm_word(sA.data(), addr, r, l);
          }
          for (int j = 0; j < 4; j++) {
            uint32_t addr[32];
            for (int l = 0; l < 32; l++) addr[l] = swz(b_row(warp, j, l), b_chunk(ks, l));
            for (int l = 0; l < 32; l++) {
              bf[2 * j][l][0] = ldsm_word(sB.data(), addr, 0, l);
              bf[2 * j][l][1] = ldsm_word(sB.data(), addr, 1, l);
              bf[2 * j + 1][l][0] = ldsm_word(sB.data(), addr, 2, l);
              bf[2 * j + 1][l][1] = ldsm_word(sB.data(), addr, 3, l);
            }
          }
          for (int i = 0; i < 4; i++)
            for (int j = 0; j < 8; j++) {
              int tmp[32][4];
              for (int l = 0; l < 32; l++)
                for (int e = 0; e < 4; e++) tmp[l][e] = acc[warp][i][j][l][e];
              uint32_t a2[32][4], b2[32][2];
              for (int l = 0; l < 32; l++) {
                for (int r = 0; r < 4; r++) a2[l][r] = af[i][l][r];
                b2[l][0] = bf[j][l][0];
                b2[l][1] = bf[j][l][1];
              }
              mma_emu(tmp, a2, b2);
              for (int l = 0; l < 32; l++)
                for (int e = 0; e < 4; e++) acc[warp][i][j][l][e] = tmp[l][e];
            }
        }
        if (kt & 1) {
          for (int l = 0; l < 32; l++) {
            uint32_t x = 0;
            for (int i = 0; i < 4; i++)
              for (int j = 0; j < 8; j++)
                for (int e = 0; e < 4; e++) x ^= (uint32_t)acc[warp][i][j][l][e];
            uint32_t& v = jp[warp][l][(kt >> 1) & 15];
            v = ((v << 13) | (v >> 19)) ^ x;
          }
        }
      }
    }
    for (int warp = 0; warp < THREADS / 32; warp++)
      for (int l = 0; l < 32; l++) {
        uint32_t tr = tile_row(bm, warp, l), tc = tile_col(bn, warp, l);
        if (tr % prl::PATTERN_PERIOD >= 8 || (tc % prl::PATTERN_PERIOD) % 2 || tc % prl::PATTERN_PERIOD >= 8) bad_origin++;
        for (int u = 0; u < 8; u++)
          for (int v = 0; v < 16; v++) covered[(size_t)(tr + prl::ROWS_LIST[u]) * N + tc + prl::COLS_LIST[v]]++;
        uint32_t ref[16];
        prl::jackpot_words(An.data(), Bn.data(), K, tr, tc, ref);
        if (memcmp(ref, jp[warp][l], 64)) bad++;
        tiles++;
      }
  }
  int cov_bad = 0;
  for (int c : covered) cov_bad += c != 1;
  printf("tiles emulated: %d, transcript mismatches: %d, bad tile origins: %d, C entries not covered exactly once: %d\n",
         tiles, bad, bad_origin, cov_bad);
  bool ok = !bad && !bad_origin && !cov_bad && tiles == M * N / 128;
  printf(ok ? "EMULATION PASSED\n" : "EMULATION FAILED\n");
  return ok ? 0 : 1;
}
