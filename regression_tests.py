"""Generate reviewable unittest cases from the *previous* public Python API."""
from __future__ import annotations

import ast
import difflib
import hashlib
import keyword
from pathlib import PurePosixPath

from self_improvement import apply_multi_file_unified_diff, related_test_path, split_multi_file_unified_diff


def _functions(source: str) -> dict:
    public = {}
    for top in ast.parse(source).body:
        if isinstance(top, ast.ClassDef) and not top.name.startswith("_"):
            prefix, nodes = top.name + ".", top.body
        else:
            prefix, nodes = "", [top]
        for node in nodes:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_") and not (prefix and node.name == "__init__"):
                continue
            if any(not isinstance(d, ast.Name) or d.id not in {"staticmethod", "classmethod"}
                   for d in node.decorator_list):
                continue
            public[prefix + node.name] = node
    return public


def _guard_case(node: ast.FunctionDef, positional: list[ast.arg]) -> str:
    """Preserve simple literal boundary behavior without importing or evaluating the project."""
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    if len(positional) != 1 or node.args.kwonlyargs or not body or not isinstance(body[0], ast.If):
        return ""
    guard = body[0]
    cond = guard.test
    if not (isinstance(cond, ast.Compare) and len(cond.ops) == 1
            and isinstance(cond.ops[0], (ast.Is, ast.Eq))
            and isinstance(cond.left, ast.Name) and cond.left.id == positional[0].arg
            and isinstance(cond.comparators[0], ast.Constant)
            and len(guard.body) == 1 and isinstance(guard.body[0], ast.Return)
            and isinstance(guard.body[0].value, ast.Constant)):
        return ""
    arg, expected = cond.comparators[0].value, guard.body[0].value.value
    if isinstance(cond.ops[0], ast.Is) and arg is not None and not isinstance(arg, bool):
        return ""
    if not all(type(v) in (str, bool, int, type(None)) and len(repr(v)) <= 100 for v in (arg, expected)):
        return ""
    return f"self.assertEqual(fn({arg!r}), {expected!r})"


def generate_regression_tests(path: str, original: str, updated: str | None = None) -> str:
    """Cover old valid calls, async/sync mode and explicit literal guards."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or any(not p.isidentifier() or keyword.iskeyword(p) for p in parts):
        return ""
    module = ".".join(parts)
    before = _functions(original)
    after = _functions(updated) if updated is not None else {}
    cases = []
    for index, (name, node) in enumerate(before.items(), 1):
        if name in after and ast.dump(node) == ast.dump(after[name]):
            continue
        args = node.args
        positional = args.posonlyargs + args.args
        offset = int(any(d.id == "classmethod" for d in node.decorator_list))
        required = max(0, len(positional) - len(args.defaults) - offset)
        required_keys = [a.arg for a, default in zip(args.kwonlyargs, args.kw_defaults) if default is None]
        all_keys = [a.arg for a in args.kwonlyargs]
        named_args = args.args[1:] if offset and not args.posonlyargs else args.args
        patterns = [
            (required, required_keys),
            (len(positional) - offset, all_keys),
            (max(0, len(args.posonlyargs) - offset), [a.arg for a in named_args] + all_keys),
        ]
        if args.vararg:
            patterns.append((len(positional) - offset + 1, all_keys))
        if args.kwarg:
            patterns.append((required, required_keys + ["_ish_extra_argument"]))
        checks = [f"self.assertEqual(inspect.iscoroutinefunction(fn), {isinstance(node, ast.AsyncFunctionDef)})",
                  "signature = inspect.signature(fn)"]
        for count, keys in patterns:
            call = ", ".join(["None"] * count + [f"{key}=None" for key in keys])
            line = f"signature.bind({call})"
            if line not in checks:
                checks.append(line)
        if "." not in name and isinstance(node, ast.FunctionDef):
            guard = _guard_case(node, positional)
            if guard:
                checks.append(guard)
        cases.extend(["", f"    def test_{name.replace('.', '_')}_{index}(self):",
                      "        import inspect", "        from importlib import import_module",
                      f"        fn = import_module({module!r}).{name}"])
        cases.extend("        " + check for check in checks)
        if len(cases) >= 500:
            break
    if not cases:
        return ""
    digest = hashlib.sha256("\n".join(cases).encode()).hexdigest()[:12]
    lines = ["import unittest as _ish_unittest", "", "",
             f"class ISHRegression_{digest}(_ish_unittest.TestCase):", *cases]
    result = "\n".join(lines) + "\n"
    compile(result, path, "exec")
    return result


def add_regression_tests(sources: dict[str, str | None], patch: str, target: str) -> str:
    """Extend only the paired test section. Preserve the model's behavioral tests."""
    test = related_test_path(target)
    changed = apply_multi_file_unified_diff(sources, patch, allow_subset=True)
    if target not in changed or test not in changed:
        return patch
    generated = generate_regression_tests(target, sources[target] or "", changed[target])
    if not generated or generated.strip() in changed[test]:
        return patch
    combined = changed[test].rstrip() + "\n\n\n" + generated
    compile(combined, test, "exec")
    old = sources[test]
    sections = split_multi_file_unified_diff(patch)
    sections[test] = "\n".join(difflib.unified_diff(
        (old or "").splitlines(), combined.splitlines(),
        fromfile=f"a/{test}" if old is not None else "/dev/null", tofile=f"b/{test}", lineterm="",
    ))
    result = "\n".join(section.rstrip("\n") for section in sections.values()) + "\n"
    verified = apply_multi_file_unified_diff(sources, result, allow_subset=True)
    if verified[test].splitlines() != combined.splitlines():
        raise ValueError("Регрессионные тесты не совпали с предварительным просмотром.")
    return result
