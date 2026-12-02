"""Keep the Core-qualified and public names of each SDK module identical."""

import importlib
import importlib.util
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path


_root = Path(__file__).resolve().parent
_names = {path.stem for path in _root.glob("sakura_*.py")}


def _publish(module):
    name = module.__name__
    sys.modules[f"{__name__}.{name}"] = module
    setattr(sys.modules[__name__], name, module)


class _PublicSdkLoader(SourceFileLoader):
    def exec_module(self, module):
        super().exec_module(module)
        _publish(module)


class _SdkAliases:
    def find_spec(self, fullname, path, target=None):
        if fullname in _names:
            source = str(_root / (fullname + ".py"))
            return importlib.util.spec_from_file_location(fullname, source, loader=_PublicSdkLoader(fullname, source))
        if fullname.removeprefix(__name__ + ".") in _names:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        _publish(importlib.import_module(module.__name__.rsplit(".", 1)[1]))


if str(_root) not in sys.path:
    sys.path.append(str(_root))
for _name in _names.intersection(sys.modules):
    _publish(sys.modules[_name])
sys.meta_path.insert(0, _SdkAliases())
