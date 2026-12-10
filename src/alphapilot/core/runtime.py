"""显式运行时控制：线程数与随机种子（替代 qtc 的 import 副作用，quant-core.md §0）。"""

import os
import random

import numpy as np


def configure_threads(threads: int = 4) -> None:
    """显式限制数值库线程数，保证 HGB / BLAS 求和顺序与性能可控。"""
    if threads < 1:
        raise ValueError(f"threads 必须 >= 1：{threads}")
    value = str(threads)
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[var] = value
    try:
        from threadpoolctl import threadpool_limits

        threadpool_limits(limits=threads)
    except ImportError:
        pass


def set_seed(seed: int = 0, *, threads: int | None = None) -> np.random.Generator:
    """固定 Python random 种子并返回独立的 numpy Generator（不调用已禁用的全局 numpy.random.seed）。"""
    random.seed(seed)
    if threads is not None:
        configure_threads(threads)
    return np.random.default_rng(seed)
