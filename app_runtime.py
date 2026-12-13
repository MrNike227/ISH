# -*- coding: utf-8 -*-
"""Selective runtime dependency binding for extracted ISHApp feature modules.

The extracted modules are imported independently. At application assembly time
we discover the module-level names actually loaded by their functions/methods
and inject only those names from main.py. This is a compatibility bridge while
the remaining shared dependencies are migrated to explicit service objects.
"""
from __future__ import annotations

import builtins
import dis
import inspect
from types import CodeType, ModuleType
from typing import Any


class FeatureModuleDependencyError(ImportError):
    """Raised when a feature module requires a name not exported by main.py."""

    def __init__(self, module_name: str, missing: tuple[str, ...], source: str) -> None:
        self.module_name = module_name
        self.missing = missing
        self.source = source
        names = ", ".join(missing)
        super().__init__(
            f"Feature module '{module_name}' ({source}) has unresolved runtime "
            f"dependencies: {names}. Import the dependency locally or export it "
            "from main.py before assembling ISHApp."
        )


def _module_functions(module: ModuleType):
    """Yield functions defined by this module, including class/property methods."""
    for value in tuple(vars(module).values()):
        if inspect.isfunction(value) and value.__module__ == module.__name__:
            yield value
            continue
        if not inspect.isclass(value) or value.__module__ != module.__name__:
            continue
        for member in vars(value).values():
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            elif isinstance(member, property):
                for accessor in (member.fget, member.fset, member.fdel):
                    if accessor is not None and accessor.__module__ == module.__name__:
                        yield accessor
                continue
            if inspect.isfunction(member) and member.__module__ == module.__name__:
                yield member


def _nested_code_objects(root: CodeType):
    """Include comprehensions, generators and nested functions in the audit."""
    pending = [root]
    seen: set[CodeType] = set()
    while pending:
        code = pending.pop()
        if code in seen:
            continue
        seen.add(code)
        yield code
        pending.extend(item for item in code.co_consts if isinstance(item, CodeType))


def inspect_feature_module_dependencies(
    main_namespace: dict[str, Any],
    module: ModuleType,
) -> dict[str, tuple[str, ...]]:
    """Report the global names this module needs from main.py.

    Names imported or defined by the feature module itself, and Python builtins,
    are excluded. Bytecode LOAD_GLOBAL/LOAD_NAME instructions are used instead
    of copying all of main.py's namespace into every module.
    """
    if not isinstance(module, ModuleType):
        raise TypeError("module must be a Python module")

    required: set[str] = set()
    for function in _module_functions(module):
        for code in _nested_code_objects(function.__code__):
            for instruction in dis.get_instructions(code):
                if instruction.opname not in {"LOAD_GLOBAL", "LOAD_NAME"}:
                    continue
                name = instruction.argval
                if not isinstance(name, str):
                    continue
                if name in vars(module) or name in vars(builtins):
                    continue
                required.add(name)

    ordered = tuple(sorted(required))
    available = tuple(name for name in ordered if name in main_namespace)
    missing = tuple(name for name in ordered if name not in main_namespace)
    return {"required": ordered, "available": available, "missing": missing}


def bind_main_globals(
    main_namespace: dict[str, Any],
    *feature_modules: ModuleType,
    declared: dict[ModuleType, tuple[str, ...]] | None = None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Bind only referenced names and return an auditable per-module report.

    This preserves the historical main.py facade without the previous blanket
    namespace copy. Unresolved dependencies fail at startup with the owning
    module and symbol names, rather than surfacing later as NameError at runtime.

    With an explicit declaration the hot startup path skips disassembly.
    Dynamic lookups via eval/exec/globals() are intentionally not inferred;
    those dependencies must be imported/declared locally by their module.
    """
    reports: dict[str, dict[str, tuple[str, ...]]] = {}
    for module in feature_modules:
        if declared is None:
            report = inspect_feature_module_dependencies(main_namespace, module)
        else:
            required = declared.get(module, ())
            report = {"required": required, "missing": tuple(
                name for name in required if name not in main_namespace
            )}
        if report["missing"]:
            raise FeatureModuleDependencyError(
                module.__name__,
                report["missing"],
                str(getattr(module, "__file__", "<unknown source>")),
            )

        bindings = {name: main_namespace[name] for name in report["required"]}
        module.__dict__.update(bindings)
        reports[module.__name__] = {
            "required": report["required"],
            "bound": tuple(sorted(bindings)),
            "missing": (),
        }
    return reports
