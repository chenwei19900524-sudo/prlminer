// layout.h — index math of the sm_86 GEMM kernel, shared by the kernel and the CPU emulator test.
#pragma once
#include <stdint.h>

#ifdef __CUDACC__
#define LY_HD __host__ __device__ __forceinline__
#else
#define LY_HD static inline
#endif

namespace ly {
constexpr int BM = 128, BN = 256, BK = 64, THREADS = 256, WARP_M = 64, WARP_N = 64;

// byte offset of 16-byte chunk `chunk` of row `row` inside a [rows][64B] smem tile (XOR swizzle)
LY_HD uint32_t swz(int row, int chunk) { return (uint32_t)(row * 64 + ((chunk ^ ((row >> 1) & 3)) << 4)); }

// cp.async mapping: linear 16B-chunk id -> (row, chunk) of the tile
LY_HD int ld_row(int c) { return c >> 2; }
LY_HD int ld_chunk(int c) { return c & 3; }

LY_HD int warp_m(int warp) { return warp >> 2; }
LY_HD int warp_n(int warp) { return warp & 3; }

// ldmatrix.x4 address of lane for A m-tile i (16 rows) at k32 step ks
LY_HD int a_row(int warp, int i, int lane) { return warp_m(warp) * WARP_M + i * 16 + (lane & 7) + ((lane >> 3) & 1) * 8; }
LY_HD int a_chunk(int ks, int lane) { return ks * 2 + (lane >> 4); }
// ldmatrix.x4 address of lane for B n-tile pair (2j, 2j+1) at k32 step ks
LY_HD int b_row(int warp, int j, int lane) { return warp_n(warp) * WARP_N + j * 16 + (lane & 7) + (lane >> 4) * 8; }
LY_HD int b_chunk(int ks, int lane) { return ks * 2 + ((lane >> 3) & 1); }

// origin (minimum row / column) of the jackpot tile owned by a thread
LY_HD uint32_t tile_row(int bm, int warp, int lane) { return bm * BM + warp_m(warp) * WARP_M + (lane >> 2); }
LY_HD uint32_t tile_col(int bn, int warp, int lane) { return bn * BN + warp_n(warp) * WARP_N + 2 * (lane & 3); }

// grouped rasterization: block id -> (bm, bn)
LY_HD void raster(int pid, int TM, int TN, int& bm, int& bn) {
  const int GROUP = 16;
  const int in_group = GROUP * TN;
  const int first_m = (pid / in_group) * GROUP;
  const int rem = TM - first_m;
  const int gsz = rem < GROUP ? rem : GROUP;
  bm = first_m + ((pid % in_group) % gsz);
  bn = (pid % in_group) / gsz;
}
}  // namespace ly
