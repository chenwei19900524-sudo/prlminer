# Build libprlminer.so (needs CUDA toolkit >= 11.4 for sm_86; the .so only needs the NVIDIA driver at runtime)
NVCC   ?= nvcc
ARCH   ?= -gencode arch=compute_86,code=sm_86 -gencode arch=compute_80,code=sm_80 -gencode arch=compute_86,code=compute_86
FLAGS  ?= -O3 -std=c++17 -lineinfo --use_fast_math -Xptxas -v
OUT    := build/libprlminer.so

all: $(OUT)

$(OUT): engine.cu core.h pb3.h
	@mkdir -p build
	$(NVCC) $(FLAGS) $(ARCH) -cudart static -Xcompiler -fPIC -shared engine.cu -o $@ 2>&1 | tee build/ptxas.log | grep -E "error|warning|k_gemm_jackpot|Used [0-9]+ registers|spill" || true
	@test -f $@ && echo "built $@"
	@if grep -A2 "k_gemm_jackpotILb0" build/ptxas.log | grep -q "[1-9][0-9]* bytes spill"; then \
	  echo "WARNING: GEMM kernel spills registers - performance will be low"; fi

# host-only tests (no GPU needed)
B3 := third_party/blake3
B3SRC := $(B3)/blake3.c $(B3)/blake3_dispatch.c $(B3)/blake3_portable.c
B3DEF := -DBLAKE3_NO_SSE2 -DBLAKE3_NO_SSE41 -DBLAKE3_NO_AVX2 -DBLAKE3_NO_AVX512

test:
	@mkdir -p build/obj
	@for f in $(B3SRC); do gcc -O2 -fPIC $(B3DEF) -c $$f -o build/obj/$$(basename $$f .c).o; done
	g++ -O2 -std=c++17 tests/test_core.cpp build/obj/*.o -o build/test_core && ./build/test_core
	g++ -O2 -std=c++17 -shared -fPIC tests/ref_shim.cpp build/obj/*.o -o build/libref.so
	python3 tests/test_vs_rust_port.py build/libref.so
	g++ -O2 -std=c++17 tests/test_kernel_emu.cpp -o build/test_kernel_emu && ./build/test_kernel_emu

clean:
	rm -rf build

.PHONY: all test clean
