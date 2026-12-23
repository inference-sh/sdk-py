"""Maku Python SDK: the inferencesh package under the Maku name.

`maku` and every `maku.<sub>` module are the inferencesh modules themselves,
so classes, isinstance checks and module state are shared between the two
names.
"""

import importlib
import importlib.abc
import importlib.util
import sys

import inferencesh as _inferencesh
from inferencesh import *  # noqa: F401,F403
from inferencesh import __all__, __version__  # noqa: F401

_TARGET = "inferencesh"
_real_specs = {}


class _AliasFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Resolves maku.<sub> to the already-importable inferencesh.<sub>."""

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(__name__ + "."):
            return None
        real = _TARGET + fullname[len(__name__):]
        if importlib.util.find_spec(real) is None:
            return None
        return importlib.util.spec_from_loader(fullname, self)

    def create_module(self, spec):
        module = importlib.import_module(_TARGET + spec.name[len(__name__):])
        # The import system sets __spec__ on whatever create_module returns;
        # keep the real one so inferencesh.<sub> is left as it was.
        _real_specs[spec.name] = module.__spec__
        return module

    def exec_module(self, module):
        module.__spec__ = _real_specs.pop(module.__spec__.name)


sys.meta_path.insert(0, _AliasFinder())


def __getattr__(name):
    return getattr(_inferencesh, name)
