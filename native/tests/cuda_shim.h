// Minimal stand-in for the CUDA headers so clang's NVPTX backend can type-check engine.cu
// in a sandbox without the CUDA toolkit (tests only; real builds use nvcc and cuda_runtime.h).
#pragma once
#ifndef __CUDACC__
#define __CUDACC__ 1
#endif
#define __align__(n) __attribute__((aligned(n)))
#include <stddef.h>
#include <stdint.h>
#define __host__ __attribute__((host))
#define __device__ __attribute__((device))
#define __global__ __attribute__((global))
#define __shared__ __attribute__((shared))
#define __constant__ __attribute__((constant))
#define __forceinline__ __inline__ __attribute__((always_inline))
#define __launch_bounds__(...) __attribute__((launch_bounds(__VA_ARGS__)))

struct uint3 { unsigned x, y, z; };
struct dim3 { unsigned x, y, z; __host__ __device__ dim3(unsigned a = 1, unsigned b = 1, unsigned c = 1) : x(a), y(b), z(c) {} };
struct __attribute__((aligned(16))) uint4 { unsigned x, y, z, w; };
__host__ __device__ static inline uint4 make_uint4(unsigned a, unsigned b, unsigned c, unsigned d) { uint4 r; r.x = a; r.y = b; r.z = c; r.w = d; return r; }

#define threadIdx_x __nvvm_read_ptx_sreg_tid_x()
struct __tid_t { __device__ unsigned get_x() const { return __nvvm_read_ptx_sreg_tid_x(); } __declspec(property(get = get_x)) unsigned x; };
struct __bid_t { __device__ unsigned get_x() const { return __nvvm_read_ptx_sreg_ctaid_x(); } __declspec(property(get = get_x)) unsigned x; };
struct __bdim_t { __device__ unsigned get_x() const { return __nvvm_read_ptx_sreg_ntid_x(); } __declspec(property(get = get_x)) unsigned x; };
struct __gdim_t { __device__ unsigned get_x() const { return __nvvm_read_ptx_sreg_nctaid_x(); } __declspec(property(get = get_x)) unsigned x; };
extern const __device__ __tid_t threadIdx;
extern const __device__ __bid_t blockIdx;
extern const __device__ __bdim_t blockDim;
extern const __device__ __gdim_t gridDim;

__device__ static inline unsigned atomicAdd(unsigned* p, unsigned v) { return __nvvm_atom_add_gen_i((int*)p, (int)v); }
__device__ static inline unsigned __umulhi(unsigned a, unsigned b) { return __nvvm_mulhi_ui(a, b); }
__device__ static inline size_t __cvta_generic_to_shared(const void* p) { return (size_t)(__attribute__((address_space(3))) const char*)p; }
__host__ __device__ static inline int min(int a, int b) { return a < b ? a : b; }

typedef int cudaError_t;
typedef struct CUstream_st* cudaStream_t;
typedef struct CUevent_st* cudaEvent_t;
enum { cudaSuccess = 0, cudaMemcpyHostToDevice = 1, cudaMemcpyDeviceToHost = 2, cudaStreamNonBlocking = 1,
       cudaEventBlockingSync = 1, cudaEventDisableTiming = 2, cudaFuncAttributeMaxDynamicSharedMemorySize = 8 };
typedef int cudaMemcpyKind;
typedef int cudaFuncAttribute;
struct cudaDeviceProp { char name[256]; int major, minor, multiProcessorCount; };
cudaError_t cudaGetDeviceProperties(cudaDeviceProp*, int);
cudaError_t cudaGetDeviceCount(int*);
cudaError_t cudaSetDevice(int);
cudaError_t cudaMalloc(void**, size_t);
template <class T> cudaError_t cudaMalloc(T** p, size_t n) { return cudaMalloc((void**)p, n); }
cudaError_t cudaMallocHost(void**, size_t);
template <class T> cudaError_t cudaMallocHost(T** p, size_t n) { return cudaMallocHost((void**)p, n); }
cudaError_t cudaFree(void*);
cudaError_t cudaFreeHost(void*);
cudaError_t cudaMemcpy(void*, const void*, size_t, int);
cudaError_t cudaMemcpyAsync(void*, const void*, size_t, int, cudaStream_t);
cudaError_t cudaMemsetAsync(void*, int, size_t, cudaStream_t);
cudaError_t cudaStreamCreateWithFlags(cudaStream_t*, unsigned);
cudaError_t cudaStreamSynchronize(cudaStream_t);
cudaError_t cudaStreamDestroy(cudaStream_t);
cudaError_t cudaEventCreateWithFlags(cudaEvent_t*, unsigned);
cudaError_t cudaEventRecord(cudaEvent_t, cudaStream_t);
cudaError_t cudaEventSynchronize(cudaEvent_t);
cudaError_t cudaEventDestroy(cudaEvent_t);
cudaError_t cudaGetLastError();
const char* cudaGetErrorString(cudaError_t);
template <class F> cudaError_t cudaFuncSetAttribute(F, int, int) { return 0; }
// kernel launch support for clang
extern "C" int __cudaPushCallConfiguration(dim3, dim3, size_t = 0, cudaStream_t = 0);
extern "C" cudaError_t cudaLaunchKernel(const void*, dim3, dim3, void**, size_t, cudaStream_t);
extern "C" cudaError_t cudaConfigureCall(dim3, dim3, size_t = 0, cudaStream_t = 0);
