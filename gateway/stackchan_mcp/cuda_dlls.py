"""Make NVIDIA's pip-wheel DLLs loadable on Windows.

The ``*-cuda`` extras install CUDA libraries from NVIDIA's wheels
(``nvidia-cublas-cu12``, ``nvidia-cudnn-cu12``, ...), which put their DLLs
under ``site-packages/nvidia/<lib>/bin``. Windows does not search there.
Loading the main DLLs explicitly is not enough either: cuDNN loads its
sub-libraries (for example ``cudnn_engines_tensor_ir64_9.dll``) by name on
first use. So add every such directory to the DLL search path and to PATH,
once, before the first GPU model is created. No-op elsewhere.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_added = False


def add_nvidia_dll_dirs() -> None:
    global _added
    if _added or os.name != "nt":
        return
    _added = True
    try:
        import nvidia  # type: ignore[import-not-found]
    except ImportError:
        return
    for base in getattr(nvidia, "__path__", []):
        try:
            libs = sorted(os.listdir(base))
        except OSError:
            continue
        for lib in libs:
            bin_dir = os.path.join(base, lib, "bin")
            if os.path.isdir(bin_dir):
                os.add_dll_directory(bin_dir)
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
                logger.debug("added CUDA DLL directory %s", bin_dir)
