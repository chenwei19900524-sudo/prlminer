// engine.cu — PRL (Pearl, cert v2/v3 dense Int7) mining engine for NVIDIA Ampere (sm_86, RTX 3090).
//
// Per iteration (one "nonce"):
//   host : patch nonce into B^T[0][0..11), refresh BLAKE3 tree path, derive noise seeds
//   gpu  : noise factors (BLAKE3) -> noised A, noised B^T -> int8 tensor-core GEMM with the
//          jackpot (XOR/rotate transcript + keyed BLAKE3) fused in registers; C is never stored.
//
// Each thread of the GEMM kernel owns exactly one jackpot tile:
//   rows {0,8,..,56}, cols {0,1,8,9,..,56,57}  (the m16n8k32 accumulator layout of a 64x64 warp tile)
// so the per-tile XOR needs no shuffles and no shared memory traffic.
//
// No dev fee: every share found belongs to the configured wallet.
#include <cuda_runtime.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <stdlib.h>
#include <random>
#include <vector>
#include "core.h"
#include "layout.h"

#define PRL_MAXF 16
#define PRL_RING 3

namespace {

using ly::BM; using ly::BN; using ly::BK; using ly::THREADS;
constexpr int STAGES = 3;
constexpr int SMEM_AB = STAGES * (BM + BN) * BK;    // 73728
constexpr int SMEM_TOTAL = SMEM_AB + 16 * THREADS * 4;  // + jackpot transcripts = 90112

struct Words8 { uint32_t w[8]; };

struct DevResult {
  uint32_t count;
  uint32_t rows[PRL_MAXF];
  uint32_t cols[PRL_MAXF];
};

// ---------------------------------------------------------------- PTX helpers
__device__ __forceinline__ void cp_async16(uint32_t smem, const void* gmem) {
  asm volatile("cp.async.cg.shared.global [%0], [%1], 16;\n" ::"r"(smem), "l"(gmem));
}
__device__ __forceinline__ void cp_async_commit() { asm volatile("cp.async.commit_group;\n" ::); }
template <int N>
__device__ __forceinline__ void cp_async_wait() { asm volatile("cp.async.wait_group %0;\n" ::"n"(N) : "memory"); }

__device__ __forceinline__ void ldsm_x4(uint32_t& r0, uint32_t& r1, uint32_t& r2, uint32_t& r3, uint32_t addr) {
  asm volatile("ldmatrix.sync.aligned.m8n8.x4.shared.b16 {%0,%1,%2,%3}, [%4];\n"
               : "=r"(r0), "=r"(r1), "=r"(r2), "=r"(r3)
               : "r"(addr));
}

__device__ __forceinline__ void mma_s8(int (&c)[4], const uint32_t (&a)[4], uint32_t b0, uint32_t b1) {
  asm volatile(
      "mma.sync.aligned.m16n8k32.row.col.s32.s8.s8.s32 {%0,%1,%2,%3}, {%4,%5,%6,%7}, {%8,%9}, "
      "{%0,%1,%2,%3};\n"
      : "+r"(c[0]), "+r"(c[1]), "+r"(c[2]), "+r"(c[3])
      : "r"(a[0]), "r"(a[1]), "r"(a[2]), "r"(a[3]), "r"(b0), "r"(b1));
}

__device__ __forceinline__ bool leq256(const uint32_t h[8], const Words8& t) {
#pragma unroll
  for (int i = 7; i >= 0; i--) {
    if (h[i] < t.w[i]) return true;
    if (h[i] > t.w[i]) return false;
  }
  return true;
}

// ---------------------------------------------------------------- GEMM + jackpot
// An: M x K row-major, Bn: N x K row-major (= B^T). Requires M%128==0, N%256==0, K%128==0.
template <bool DBG>
__global__ void __launch_bounds__(THREADS, 1)
    k_gemm_jackpot(const int8_t* __restrict__ An, const int8_t* __restrict__ Bn, int M, int N, int K,
                   Words8 a_seed, Words8 target, DevResult* __restrict__ res, uint32_t* __restrict__ dbg) {
  extern __shared__ __align__(128) uint8_t smem[];
  uint32_t* sJ = reinterpret_cast<uint32_t*>(smem + SMEM_AB);

  const int tid = threadIdx.x, lane = tid & 31, warp = tid >> 5;

  // grouped rasterization for L2 reuse
  int bm, bn;
  ly::raster(blockIdx.x, M / BM, N / BN, bm, bn);
  const int8_t* gA = An + (size_t)bm * BM * K;
  const int8_t* gB = Bn + (size_t)bn * BN * K;

  const uint32_t sA0 = (uint32_t)__cvta_generic_to_shared(smem);
  const uint32_t sB0 = sA0 + STAGES * BM * BK;

#pragma unroll
  for (int j = 0; j < 16; j++) sJ[j * THREADS + tid] = 0;

  auto load_stage = [&](int stage, int kt) {
    const int8_t* a = gA + (size_t)kt * BK;
    const int8_t* b = gB + (size_t)kt * BK;
#pragma unroll
    for (int i = 0; i < 2; i++) {
      int c = tid + i * THREADS, row = ly::ld_row(c), ch = ly::ld_chunk(c);
      cp_async16(sA0 + stage * BM * BK + ly::swz(row, ch), a + (size_t)row * K + ch * 16);
    }
#pragma unroll
    for (int i = 0; i < 4; i++) {
      int c = tid + i * THREADS, row = ly::ld_row(c), ch = ly::ld_chunk(c);
      cp_async16(sB0 + stage * BN * BK + ly::swz(row, ch), b + (size_t)row * K + ch * 16);
    }
  };

  const int KT = K / BK;
#pragma unroll
  for (int s = 0; s < STAGES - 1; s++) {
    if (s < KT) load_stage(s, s);
    cp_async_commit();
  }

  int acc[4][8][4];
#pragma unroll
  for (int i = 0; i < 4; i++)
#pragma unroll
    for (int j = 0; j < 8; j++)
#pragma unroll
      for (int e = 0; e < 4; e++) acc[i][j][e] = 0;

  for (int kt = 0; kt < KT; kt++) {
    cp_async_wait<STAGES - 2>();
    __syncthreads();
    const int nk = kt + STAGES - 1;
    if (nk < KT) load_stage(nk % STAGES, nk);
    cp_async_commit();

    const int stage = kt % STAGES;
    const uint32_t aS = sA0 + stage * BM * BK, bS = sB0 + stage * BN * BK;
#pragma unroll
    for (int ks = 0; ks < 2; ks++) {
      uint32_t af[4][4], bf[8][2];
#pragma unroll
      for (int i = 0; i < 4; i++) {
        ldsm_x4(af[i][0], af[i][1], af[i][2], af[i][3], aS + ly::swz(ly::a_row(warp, i, lane), ly::a_chunk(ks, lane)));
      }
#pragma unroll
      for (int j = 0; j < 4; j++) {
        ldsm_x4(bf[2 * j][0], bf[2 * j][1], bf[2 * j + 1][0], bf[2 * j + 1][1],
                bS + ly::swz(ly::b_row(warp, j, lane), ly::b_chunk(ks, lane)));
      }
#pragma unroll
      for (int i = 0; i < 4; i++)
#pragma unroll
        for (int j = 0; j < 8; j++) mma_s8(acc[i][j], af[i], bf[j][0], bf[j][1]);
    }

    if (kt & 1) {  // finished one rank-128 slice of K: fold the running tile into the transcript
      uint32_t x = 0;
#pragma unroll
      for (int i = 0; i < 4; i++)
#pragma unroll
        for (int j = 0; j < 8; j++)
#pragma unroll
          for (int e = 0; e < 4; e++) x ^= (uint32_t)acc[i][j][e];
      const int idx = ((kt >> 1) & 15) * THREADS + tid;
      const uint32_t v = sJ[idx];
      sJ[idx] = ((v << 13) | (v >> 19)) ^ x;
    }
  }
  cp_async_wait<0>();

  uint32_t jp[16], h[8];
#pragma unroll
  for (int j = 0; j < 16; j++) jp[j] = sJ[j * THREADS + tid];
  pb3_hash64_words(a_seed.w, jp, h);

  const uint32_t t_rows = ly::tile_row(bm, warp, lane);
  const uint32_t t_cols = ly::tile_col(bn, warp, lane);
  if (DBG) {
    size_t o = ((size_t)blockIdx.x * THREADS + tid) * 10;
    dbg[o] = t_rows;
    dbg[o + 1] = t_cols;
#pragma unroll
    for (int i = 0; i < 8; i++) dbg[o + 2 + i] = h[i];
  }
  if (leq256(h, target)) {
    uint32_t p = atomicAdd(&res->count, 1u);
    if (p < PRL_MAXF) {
      res->rows[p] = t_rows;
      res->cols[p] = t_cols;
    }
  }
}

// ---------------------------------------------------------------- noise
__device__ __forceinline__ void dev_noise_hash(uint32_t index, uint32_t label0, const uint32_t key[8], int prepend,
                                               uint32_t out[8]) {
  uint32_t msg[16];
#pragma unroll
  for (int i = 0; i < 16; i++) msg[i] = 0;
  msg[prepend] = 1u + index;
  msg[8] = label0;      // "A_te" / "B_te"
  msg[9] = 0x726F736Eu;  // "nsor"
  pb3_hash64_words(key, msg, out);
}

// tasks: [0,4M) EAL, [4M,4M+4N) EBR, then K/8 permA, K/8 permB
__global__ void k_noise(Words8 a_seed, Words8 b_seed, int M, int N, int K, int8_t* __restrict__ EAL,
                        int8_t* __restrict__ EBR, uint8_t* __restrict__ PA, uint8_t* __restrict__ PB) {
  const uint32_t LA = 0x65745F41u, LB = 0x65745F42u;
  long total = 4L * M + 4L * N + K / 4;
  for (long t = blockIdx.x * (long)blockDim.x + threadIdx.x; t < total; t += (long)gridDim.x * blockDim.x) {
    uint32_t h[8];
    if (t < 4L * M + 4L * N) {  // uniform noise rows (E_AL then E_BR)
      bool isA = t < 4L * M;
      uint32_t b = (uint32_t)(isA ? t : t - 4L * M);
      dev_noise_hash(b, isA ? LA : LB, isA ? a_seed.w : b_seed.w, 0, h);
      int8_t* dst = (isA ? EAL : EBR) + (size_t)b * 32;
      uint32_t packed[8];
#pragma unroll
      for (int i = 0; i < 8; i++) {
        uint32_t w = h[i], o = 0;
#pragma unroll
        for (int j = 0; j < 4; j++) o |= (uint32_t)(uint8_t)((int)((w >> (8 * j)) & 63) - 32) << (8 * j);
        packed[i] = o;
      }
      uint4* d4 = reinterpret_cast<uint4*>(dst);
      d4[0] = make_uint4(packed[0], packed[1], packed[2], packed[3]);
      d4[1] = make_uint4(packed[4], packed[5], packed[6], packed[7]);
    } else {
      long u = t - 4L * M - 4L * N;
      bool isA = u < K / 8;
      uint32_t i = (uint32_t)(isA ? u : u - K / 8);
      dev_noise_hash(i, isA ? LA : LB, isA ? a_seed.w : b_seed.w, 1, h);
      uint8_t* dst = (isA ? PA : PB) + (size_t)i * 16;
#pragma unroll
      for (int j = 0; j < 8; j++) {
        uint32_t x = h[j];
        uint32_t first = x & (prl::RANK - 1);
        uint32_t second = first ^ (1u + __umulhi((uint32_t)(prl::RANK - 1), x));
        dst[2 * j] = (uint8_t)first;
        dst[2 * j + 1] = (uint8_t)second;
      }
    }
  }
}

// out[r][l] = X[r][l] + E[r][perm[l].first] - E[r][perm[l].second]; K <= 8192
__global__ void k_apply(const int8_t* __restrict__ X, const int8_t* __restrict__ E, const uint8_t* __restrict__ P,
                        int rows, int K, int8_t* __restrict__ out) {
  extern __shared__ __align__(16) uint8_t sp[];  // 2K perm bytes + 128 noise row
  uint8_t* sP = sp;
  int8_t* sE = reinterpret_cast<int8_t*>(sp + 2 * K);
  for (int i = threadIdx.x; i < 2 * K / 16; i += blockDim.x)
    reinterpret_cast<uint4*>(sP)[i] = reinterpret_cast<const uint4*>(P)[i];
  const int groups = K / 16;
  for (int r = blockIdx.x; r < rows; r += gridDim.x) {
    __syncthreads();
    if (threadIdx.x < 8) reinterpret_cast<uint4*>(sE)[threadIdx.x] = reinterpret_cast<const uint4*>(E + (size_t)r * 128)[threadIdx.x];
    __syncthreads();
    for (int g = threadIdx.x; g < groups; g += blockDim.x) {
      uint4 v = reinterpret_cast<const uint4*>(X + (size_t)r * K)[g];
      uint32_t w[4] = {v.x, v.y, v.z, v.w};
#pragma unroll
      for (int q = 0; q < 4; q++) {
        uint32_t o = 0;
#pragma unroll
        for (int j = 0; j < 4; j++) {
          int l = g * 16 + q * 4 + j;
          int x = (int8_t)(w[q] >> (8 * j));
          int y = x + sE[sP[2 * l]] - sE[sP[2 * l + 1]];
          o |= (uint32_t)(uint8_t)y << (8 * j);
        }
        w[q] = o;
      }
      reinterpret_cast<uint4*>(out + (size_t)r * K)[g] = make_uint4(w[0], w[1], w[2], w[3]);
    }
  }
}

__global__ void k_chunk_cv(const uint8_t* __restrict__ data, long nchunks, Words8 key, uint32_t* __restrict__ out) {
  long c = blockIdx.x * (long)blockDim.x + threadIdx.x;
  if (c >= nchunks) return;
  const uint4* p = reinterpret_cast<const uint4*>(data + c * PB3_CHUNK_LEN);
  uint32_t cv[8], blk[16];
#pragma unroll
  for (int i = 0; i < 8; i++) cv[i] = key.w[i];
  for (int b = 0; b < 16; b++) {
#pragma unroll
    for (int q = 0; q < 4; q++) {
      uint4 v = p[b * 4 + q];
      blk[4 * q] = v.x; blk[4 * q + 1] = v.y; blk[4 * q + 2] = v.z; blk[4 * q + 3] = v.w;
    }
    uint32_t f = PB3_KEYED | (b == 0 ? PB3_CHUNK_START : 0) | (b == 15 ? PB3_CHUNK_END : 0);
    pb3_compress(cv, blk, (uint64_t)c, 64, f, cv);
  }
#pragma unroll
  for (int i = 0; i < 8; i++) out[c * 8 + i] = cv[i];
}

Words8 to_words(const uint8_t b[32]) {
  Words8 w;
  pb3_bytes_to_words(b, w.w, 8);
  return w;
}

}  // namespace

// ================================================================ host engine
extern "C" {

typedef struct {
  uint64_t nonce;
  uint32_t job_seq;
  uint32_t count;
  uint32_t rows[PRL_MAXF];
  uint32_t cols[PRL_MAXF];
} prl_result;

}  // extern "C"

struct Engine {
  int dev = 0, M = 0, N = 0, K = 0, sms = 0;
  int8_t *dA = nullptr, *dBt = nullptr, *dAn = nullptr, *dBn = nullptr, *dEAL = nullptr, *dEBR = nullptr;
  uint8_t *dPA = nullptr, *dPB = nullptr;
  uint32_t* dCV = nullptr;
  uint32_t* hCV = nullptr;
  DevResult* dRes = nullptr;  // PRL_RING
  DevResult* hRes = nullptr;  // pinned, PRL_RING
  uint8_t* hNonce = nullptr;  // pinned, PRL_RING * 16
  cudaEvent_t ev[PRL_RING];
  cudaStream_t st;
  uint64_t slot_nonce[PRL_RING];
  uint32_t slot_job[PRL_RING];
  int head = 0, inflight = 0;

  prl::Tree treeB;
  uint8_t rootA[32];
  uint8_t chunk0[PB3_CHUNK_LEN];
  uint8_t job_key[32];
  Words8 target;
  bool salted = true, have_job = false;
  uint32_t job_seq = 0;
  uint64_t next_nonce = 0;
};

static char g_err[512];
#define CK(x)                                                                                       \
  do {                                                                                              \
    cudaError_t e_ = (x);                                                                           \
    if (e_ != cudaSuccess) {                                                                        \
      snprintf(g_err, sizeof g_err, "%s:%d %s: %s", __FILE__, __LINE__, #x, cudaGetErrorString(e_)); \
      return -1;                                                                                    \
    }                                                                                               \
  } while (0)

static int launch_iteration(Engine* E, int slot, bool dbg, uint32_t* d_dbg, uint8_t a_seed[32], uint8_t b_seed[32]) {
  Words8 as = to_words(a_seed), bs = to_words(b_seed);
  CK(cudaMemsetAsync(&E->dRes[slot], 0, sizeof(DevResult), E->st));
  long tasks = 4L * E->M + 4L * E->N + E->K / 4;
  k_noise<<<(int)((tasks + 255) / 256), 256, 0, E->st>>>(as, bs, E->M, E->N, E->K, E->dEAL, E->dEBR, E->dPA, E->dPB);
  int smem_apply = 2 * E->K + 128;
  k_apply<<<E->sms * 8, 256, smem_apply, E->st>>>(E->dA, E->dEAL, E->dPA, E->M, E->K, E->dAn);
  k_apply<<<E->sms * 8, 256, smem_apply, E->st>>>(E->dBt, E->dEBR, E->dPB, E->N, E->K, E->dBn);
  int grid = (E->M / BM) * (E->N / BN);
  if (dbg)
    k_gemm_jackpot<true><<<grid, THREADS, SMEM_TOTAL, E->st>>>(E->dAn, E->dBn, E->M, E->N, E->K, as, E->target,
                                                                &E->dRes[slot], d_dbg);
  else
    k_gemm_jackpot<false><<<grid, THREADS, SMEM_TOTAL, E->st>>>(E->dAn, E->dBn, E->M, E->N, E->K, as, E->target,
                                                                 &E->dRes[slot], nullptr);
  CK(cudaGetLastError());
  CK(cudaMemcpyAsync(&E->hRes[slot], &E->dRes[slot], sizeof(DevResult), cudaMemcpyDeviceToHost, E->st));
  CK(cudaEventRecord(E->ev[slot], E->st));
  return 0;
}

// host side of one iteration: nonce -> chunk0 -> tree -> seeds; queue nonce bytes upload
static int prepare_iteration(Engine* E, int slot, uint64_t nonce, uint8_t a_seed[32], uint8_t b_seed[32]) {
  uint8_t chunk[PB3_CHUNK_LEN];
  memcpy(chunk, E->chunk0, PB3_CHUNK_LEN);
  prl::encode_nonce(nonce, reinterpret_cast<int8_t*>(chunk));
  E->treeB.update_leaf0(chunk);
  prl::derive_seeds(E->job_key, E->rootA, E->treeB.root, E->M, E->N, E->salted, a_seed, b_seed);
  memcpy(E->hNonce + slot * 16, chunk, 16);
  CK(cudaMemcpyAsync(E->dBt, E->hNonce + slot * 16, prl::NONCE_ELEMS, cudaMemcpyHostToDevice, E->st));
  return 0;
}

extern "C" {

const char* prl_last_error() { return g_err; }

int prl_device_info(int dev, char* name, int name_len, int* sm_major, int* sm_minor, int* sms) {
  cudaDeviceProp p;
  CK(cudaGetDeviceProperties(&p, dev));
  snprintf(name, name_len, "%s", p.name);
  *sm_major = p.major;
  *sm_minor = p.minor;
  *sms = p.multiProcessorCount;
  return 0;
}

int prl_device_count() {
  int n = 0;
  if (cudaGetDeviceCount(&n) != cudaSuccess) return 0;
  return n;
}

static int validate_dims(int M, int N, int K) {
  if (M % BM || N % BN || K % 128 || K < 1024 || K > 8192 || M < 128 || N < 256) {
    snprintf(g_err, sizeof g_err, "bad dims M=%d N=%d K=%d (need M%%128==0, N%%256==0, K%%128==0, 1024<=K<=8192)", M, N, K);
    return -1;
  }
  if (!prl::is_pow2((uint64_t)M * K / 1024) || !prl::is_pow2((uint64_t)N * K / 1024) || (uint64_t)M * K < 2048 ||
      (uint64_t)N * K < 2048) {
    snprintf(g_err, sizeof g_err, "M*K/1024 and N*K/1024 must be powers of two >= 2");
    return -1;
  }
  return 0;
}

void* prl_create(int dev, int M, int N, int K, const int8_t* A, const int8_t* Bt) {
  if (validate_dims(M, N, K)) return nullptr;
  Engine* E = new Engine();
  E->dev = dev; E->M = M; E->N = N; E->K = K;
  auto fail = [&](void) -> void* { delete E; return nullptr; };
#define CKN(x)                                                                                       \
  do {                                                                                               \
    cudaError_t e_ = (x);                                                                            \
    if (e_ != cudaSuccess) {                                                                         \
      snprintf(g_err, sizeof g_err, "%s:%d %s: %s", __FILE__, __LINE__, #x, cudaGetErrorString(e_)); \
      return fail();                                                                                 \
    }                                                                                                \
  } while (0)
  CKN(cudaSetDevice(dev));
  cudaDeviceProp p;
  CKN(cudaGetDeviceProperties(&p, dev));
  E->sms = p.multiProcessorCount;
  if (p.major < 8) {
    snprintf(g_err, sizeof g_err, "GPU %s (sm_%d%d) unsupported: need Ampere or newer", p.name, p.major, p.minor);
    return fail();
  }
  size_t a = (size_t)M * K, b = (size_t)N * K;
  CKN(cudaMalloc(&E->dA, a)); CKN(cudaMalloc(&E->dAn, a));
  CKN(cudaMalloc(&E->dBt, b)); CKN(cudaMalloc(&E->dBn, b));
  CKN(cudaMalloc(&E->dEAL, (size_t)M * 128)); CKN(cudaMalloc(&E->dEBR, (size_t)N * 128));
  CKN(cudaMalloc(&E->dPA, 2 * (size_t)K)); CKN(cudaMalloc(&E->dPB, 2 * (size_t)K));
  size_t maxc = (a > b ? a : b) / PB3_CHUNK_LEN;
  CKN(cudaMalloc(&E->dCV, maxc * 32));
  CKN(cudaMallocHost(&E->hCV, maxc * 32));
  CKN(cudaMalloc(&E->dRes, PRL_RING * sizeof(DevResult)));
  CKN(cudaMallocHost(&E->hRes, PRL_RING * sizeof(DevResult)));
  CKN(cudaMallocHost(&E->hNonce, PRL_RING * 16));
  CKN(cudaStreamCreateWithFlags(&E->st, cudaStreamNonBlocking));
  for (int i = 0; i < PRL_RING; i++) CKN(cudaEventCreateWithFlags(&E->ev[i], cudaEventBlockingSync | cudaEventDisableTiming));
  CKN(cudaMemcpy(E->dA, A, a, cudaMemcpyHostToDevice));
  CKN(cudaMemcpy(E->dBt, Bt, b, cudaMemcpyHostToDevice));
  memcpy(E->chunk0, Bt, PB3_CHUNK_LEN);
  CKN(cudaFuncSetAttribute(k_gemm_jackpot<false>, cudaFuncAttributeMaxDynamicSharedMemorySize, SMEM_TOTAL));
  CKN(cudaFuncSetAttribute(k_gemm_jackpot<true>, cudaFuncAttributeMaxDynamicSharedMemorySize, SMEM_TOTAL));
  memset(E->target.w, 0, sizeof E->target.w);
#undef CKN
  return E;
}

void prl_destroy(void* h) {
  Engine* E = (Engine*)h;
  if (!E) return;
  cudaSetDevice(E->dev);
  cudaStreamSynchronize(E->st);
  cudaFree(E->dA); cudaFree(E->dAn); cudaFree(E->dBt); cudaFree(E->dBn);
  cudaFree(E->dEAL); cudaFree(E->dEBR); cudaFree(E->dPA); cudaFree(E->dPB); cudaFree(E->dCV);
  cudaFree(E->dRes); cudaFreeHost(E->hRes); cudaFreeHost(E->hNonce); cudaFreeHost(E->hCV);
  for (int i = 0; i < PRL_RING; i++) cudaEventDestroy(E->ev[i]);
  cudaStreamDestroy(E->st);
  delete E;
}

// Hash the committed matrices under a new job key (GPU chunk CVs + host tree), set the share target.
// target: 32-byte little-endian uint256 (already rank-penalized for this miner's configuration).
int prl_set_job(void* h, const uint8_t job_key[32], const uint8_t target_le[32], int salted, uint32_t job_seq) {
  Engine* E = (Engine*)h;
  CK(cudaSetDevice(E->dev));
  Words8 kw = to_words(job_key);
  long ca = (long)E->M * E->K / PB3_CHUNK_LEN, cb = (long)E->N * E->K / PB3_CHUNK_LEN;
  // A
  k_chunk_cv<<<(int)((ca + 127) / 128), 128, 0, E->st>>>((const uint8_t*)E->dA, ca, kw, E->dCV);
  CK(cudaGetLastError());
  CK(cudaMemcpyAsync(E->hCV, E->dCV, ca * 32, cudaMemcpyDeviceToHost, E->st));
  CK(cudaStreamSynchronize(E->st));
  prl::Tree ta;
  ta.init_from_leaves(job_key, E->hCV, ca);
  memcpy(E->rootA, ta.root, 32);
  // B^T (leaf 0 is recomputed per nonce on the host)
  k_chunk_cv<<<(int)((cb + 127) / 128), 128, 0, E->st>>>((const uint8_t*)E->dBt, cb, kw, E->dCV);
  CK(cudaGetLastError());
  CK(cudaMemcpyAsync(E->hCV, E->dCV, cb * 32, cudaMemcpyDeviceToHost, E->st));
  CK(cudaStreamSynchronize(E->st));
  E->treeB.init_from_leaves(job_key, E->hCV, cb);
  memcpy(E->job_key, job_key, 32);
  E->target = to_words(target_le);
  E->salted = salted != 0;
  E->job_seq = job_seq;
  E->have_job = true;
  return 0;
}

void prl_set_nonce(void* h, uint64_t nonce) { ((Engine*)h)->next_nonce = nonce; }

// Queue one iteration; when the ring is full, first wait for the oldest one and return it.
// Returns 1 if *out was filled, 0 if not, -1 on error.
int prl_step(void* h, prl_result* out) {
  Engine* E = (Engine*)h;
  if (!E->have_job) { snprintf(g_err, sizeof g_err, "no job set"); return -1; }
  CK(cudaSetDevice(E->dev));
  int got = 0;
  if (E->inflight == PRL_RING) {
    int tail = (E->head + PRL_RING - E->inflight) % PRL_RING;
    CK(cudaEventSynchronize(E->ev[tail]));
    const DevResult& r = E->hRes[tail];
    out->nonce = E->slot_nonce[tail];
    out->job_seq = E->slot_job[tail];
    out->count = r.count;
    uint32_t c = r.count < PRL_MAXF ? r.count : PRL_MAXF;
    for (uint32_t i = 0; i < c; i++) { out->rows[i] = r.rows[i]; out->cols[i] = r.cols[i]; }
    E->inflight--;
    got = 1;
  }
  int slot = E->head;
  uint64_t nonce = E->next_nonce++;
  uint8_t as[32], bs[32];
  if (prepare_iteration(E, slot, nonce, as, bs)) return -1;
  if (launch_iteration(E, slot, false, nullptr, as, bs)) return -1;
  E->slot_nonce[slot] = nonce;
  E->slot_job[slot] = E->job_seq;
  E->head = (E->head + 1) % PRL_RING;
  E->inflight++;
  return got;
}

// Wait for everything in flight and drop it (used when a job is replaced with clean_jobs).
int prl_drain(void* h) {
  Engine* E = (Engine*)h;
  CK(cudaSetDevice(E->dev));
  CK(cudaStreamSynchronize(E->st));
  E->inflight = 0;
  return 0;
}

// ---------------------------------------------------------------- self test
// Runs one full iteration on a small problem with the debug kernel and checks every stage
// (noise, noised matrices, every jackpot hash, the target check) against the CPU reference.
// Returns 0 on success; prints a report to stdout.
int prl_selftest(int dev, int verbose) {
  const int M = 256, N = 512, K = 2048;
  std::mt19937_64 rng(12345);
  std::vector<int8_t> A((size_t)M * K), Bt((size_t)N * K);
  for (auto& x : A) x = (int8_t)((int)(rng() % 128) - 64);
  for (auto& x : Bt) x = (int8_t)((int)(rng() % 128) - 64);
  Engine* E = (Engine*)prl_create(dev, M, N, K, A.data(), Bt.data());
  if (!E) { printf("selftest: create failed: %s\n", g_err); return -1; }
  uint8_t jk[32], tgt[32];
  for (auto& b : jk) b = (uint8_t)rng();
  // target: top byte 0x7f.. -> about half of the tiles hit
  memset(tgt, 0xff, 32);
  tgt[31] = 0x7f;
  if (prl_set_job(E, jk, tgt, 1, 1)) { printf("selftest: set_job failed: %s\n", g_err); prl_destroy(E); return -1; }

  int errors = 0;
  // roots vs CPU
  uint8_t rA[32], rB[32];
  prl::tree_root_cpu(jk, (const uint8_t*)A.data(), A.size(), rA);
  if (memcmp(rA, E->rootA, 32)) { printf("selftest: A merkle root mismatch\n"); errors++; }

  uint64_t nonce = 0x0123456789abcdefULL;
  uint8_t as[32], bs[32];
  uint32_t* d_dbg = nullptr;
  size_t ntiles = (size_t)(M / BM) * (N / BN) * THREADS;
  if (cudaMalloc(&d_dbg, ntiles * 40) != cudaSuccess) { printf("selftest: malloc\n"); prl_destroy(E); return -1; }
  if (prepare_iteration(E, 0, nonce, as, bs) || launch_iteration(E, 0, true, d_dbg, as, bs)) {
    printf("selftest: launch failed: %s\n", g_err); cudaFree(d_dbg); prl_destroy(E); return -1;
  }
  if (cudaStreamSynchronize(E->st) != cudaSuccess) {
    printf("selftest: kernel failed: %s\n", cudaGetErrorString(cudaGetLastError())); cudaFree(d_dbg); prl_destroy(E); return -1;
  }
  // CPU reference of the full pipeline
  std::vector<int8_t> Btn = Bt;
  prl::encode_nonce(nonce, Btn.data());
  prl::tree_root_cpu(jk, (const uint8_t*)Btn.data(), Btn.size(), rB);
  uint8_t cas[32], cbs[32];
  prl::derive_seeds(jk, rA, rB, M, N, true, cas, cbs);
  if (memcmp(cas, as, 32) || memcmp(cbs, bs, 32)) { printf("selftest: seed mismatch (incremental tree)\n"); errors++; }

  std::vector<int8_t> eal((size_t)M * 128), ebr((size_t)N * 128), an((size_t)M * K), bn((size_t)N * K);
  std::vector<uint8_t> pa(2 * K), pb(2 * K);
  prl::uniform_matrix(cas, prl::SEED_LABEL_A, M, eal.data());
  prl::uniform_matrix(cbs, prl::SEED_LABEL_B, N, ebr.data());
  prl::perm_pairs(cas, prl::SEED_LABEL_A, K, pa.data());
  prl::perm_pairs(cbs, prl::SEED_LABEL_B, K, pb.data());
  for (int r = 0; r < M; r++) prl::apply_noise_row(&A[(size_t)r * K], &eal[(size_t)r * 128], pa.data(), K, &an[(size_t)r * K]);
  for (int r = 0; r < N; r++) prl::apply_noise_row(&Btn[(size_t)r * K], &ebr[(size_t)r * 128], pb.data(), K, &bn[(size_t)r * K]);

  std::vector<int8_t> g_eal(eal.size()), g_an(an.size()), g_bn(bn.size());
  std::vector<uint8_t> g_pa(pa.size());
  cudaMemcpy(g_eal.data(), E->dEAL, eal.size(), cudaMemcpyDeviceToHost);
  cudaMemcpy(g_pa.data(), E->dPA, pa.size(), cudaMemcpyDeviceToHost);
  cudaMemcpy(g_an.data(), E->dAn, an.size(), cudaMemcpyDeviceToHost);
  cudaMemcpy(g_bn.data(), E->dBn, bn.size(), cudaMemcpyDeviceToHost);
  if (g_eal != eal) { printf("selftest: E_AL mismatch\n"); errors++; }
  if (g_pa != pa) { printf("selftest: perm A mismatch\n"); errors++; }
  if (g_an != an) { printf("selftest: noised A mismatch\n"); errors++; }
  if (g_bn != bn) { printf("selftest: noised B mismatch\n"); errors++; }

  std::vector<uint32_t> dbg(ntiles * 10);
  cudaMemcpy(dbg.data(), d_dbg, ntiles * 40, cudaMemcpyDeviceToHost);
  int bad = 0, hits = 0;
  std::vector<char> seen((size_t)M * N, 0);
  for (size_t t = 0; t < ntiles; t++) {
    uint32_t tr = dbg[t * 10], tc = dbg[t * 10 + 1];
    if (tr >= (uint32_t)M || tc >= (uint32_t)N || seen[(size_t)tr * N + tc]) { bad++; continue; }
    seen[(size_t)tr * N + tc] = 1;
    uint32_t jp[16];
    uint8_t hh[32], gh[32];
    prl::jackpot_words(an.data(), bn.data(), K, tr, tc, jp);
    prl::jackpot_hash(jp, cas, hh);
    pb3_words_to_bytes(&dbg[t * 10 + 2], gh, 8);
    if (memcmp(hh, gh, 32)) bad++;
    if (prl::le256_leq(hh, tgt)) hits++;
  }
  if (bad) { printf("selftest: %d of %zu jackpot hashes mismatch\n", bad, ntiles); errors++; }
  uint32_t gcount = E->hRes[0].count;
  if ((int)gcount != hits) { printf("selftest: share count GPU=%u CPU=%d\n", gcount, hits); errors++; }
  if (verbose) printf("selftest: %zu tiles checked, %d under target\n", ntiles, hits);
  cudaFree(d_dbg);
  prl_destroy(E);
  printf(errors ? "selftest: FAILED (%d)\n" : "selftest: PASSED\n", errors);
  return errors ? 1 : 0;
}

}  // extern "C"
