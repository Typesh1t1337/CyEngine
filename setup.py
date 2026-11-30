"""Extension modules only; the package metadata lives in pyproject.toml."""
import sys

from Cython.Build import cythonize
from setuptools import Extension, setup

MODULES = [
    "cyengine.core._types",
    "cyengine.core._router",
    "cyengine.core._protocol",
    "cyengine.core._middleware",
]

COMPILE_ARGS = ["/O2"] if sys.platform == "win32" else ["-O3"]

extensions = [
    Extension(
        module,
        sources=[module.replace(".", "/") + ".pyx"],
        extra_compile_args=COMPILE_ARGS,
    )
    for module in MODULES
]

setup(
    ext_modules=cythonize(
        extensions,
        compiler_directives={
            "language_level": 3,
            "boundscheck": False,
            "wraparound": False,
            "cdivision": True,
            "nonecheck": False,
        },
    ),
)
