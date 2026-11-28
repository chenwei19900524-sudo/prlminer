"""ctypes binding for libprlminer.so (native/engine.cu)."""
from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass

import numpy as np

MAXF = 16


class _Result(ctypes.Structure):
    _fields_ = [
        ("nonce", ctypes.c_uint64),
        ("job_seq", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
        ("rows", ctypes.c_uint32 * MAXF),
        ("cols", ctypes.c_uint32 * MAXF),
    ]


@dataclass
class StepResult:
    nonce: int
    job_seq: int
    hits: list[tuple[int, int]]
    count: int


def _find_lib() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.environ.get("PRLMINER_LIB", ""), os.path.join(here, "libprlminer.so"),
              os.path.join(here, "..", "native", "build", "libprlminer.so")):
        if p and os.path.exists(p):
            return p
    raise FileNotFoundError("libprlminer.so not found; build it with `make -C native`")


_lib = None


def lib():
    global _lib
    if _lib is None:
        L = ctypes.CDLL(_find_lib())
        vp, u8p = ctypes.c_void_p, ctypes.c_char_p
        L.prl_last_error.restype = ctypes.c_char_p
        L.prl_device_count.restype = ctypes.c_int
        L.prl_device_info.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                      ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        L.prl_create.restype = vp
        L.prl_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, vp, vp]
        L.prl_destroy.argtypes = [vp]
        L.prl_set_job.argtypes = [vp, u8p, u8p, ctypes.c_int, ctypes.c_uint32]
        L.prl_set_nonce.argtypes = [vp, ctypes.c_uint64]
        L.prl_step.argtypes = [vp, ctypes.POINTER(_Result)]
        L.prl_drain.argtypes = [vp]
        L.prl_selftest.argtypes = [ctypes.c_int, ctypes.c_int]
        _lib = L
    return _lib


def last_error() -> str:
    return lib().prl_last_error().decode(errors="replace")


def device_count() -> int:
    return lib().prl_device_count()


def device_info(dev: int) -> tuple[str, int, int, int]:
    name = ctypes.create_string_buffer(256)
    a, b, c = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
    if lib().prl_device_info(dev, name, 256, ctypes.byref(a), ctypes.byref(b), ctypes.byref(c)) != 0:
        raise RuntimeError(last_error())
    return name.value.decode(), a.value, b.value, c.value


def selftest(dev: int) -> bool:
    return lib().prl_selftest(dev, 1) == 0


class Engine:
    def __init__(self, dev: int, m: int, n: int, k: int, A: np.ndarray, Bt: np.ndarray):
        assert A.dtype == np.int8 and Bt.dtype == np.int8 and A.flags.c_contiguous and Bt.flags.c_contiguous
        self.m, self.n, self.k = m, n, k
        self.h = lib().prl_create(dev, m, n, k, A.ctypes.data, Bt.ctypes.data)
        if not self.h:
            raise RuntimeError(last_error())
        self._res = _Result()

    def set_job(self, job_key: bytes, target_le: bytes, salted: bool, job_seq: int) -> None:
        if lib().prl_set_job(self.h, job_key, target_le, int(salted), job_seq) != 0:
            raise RuntimeError(last_error())

    def set_nonce(self, nonce: int) -> None:
        lib().prl_set_nonce(self.h, nonce & ((1 << 64) - 1))

    def step(self) -> StepResult | None:
        r = lib().prl_step(self.h, ctypes.byref(self._res))
        if r < 0:
            raise RuntimeError(last_error())
        if r == 0:
            return None
        res = self._res
        c = min(res.count, MAXF)
        return StepResult(res.nonce, res.job_seq, [(res.rows[i], res.cols[i]) for i in range(c)], res.count)

    def drain(self) -> None:
        if lib().prl_drain(self.h) != 0:
            raise RuntimeError(last_error())

    def close(self) -> None:
        if self.h:
            lib().prl_destroy(self.h)
            self.h = None
