"""Guard the repository's Python 3.9 compatibility boundary."""
import ast
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _version(executable):
    try:
        result = subprocess.run([executable, "--version"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True)
    except OSError:
        return None
    match = re.search(r"Python (\d+)\.(\d+)", result.stdout)
    return tuple(map(int, match.groups())) if result.returncode == 0 and match else None


def _python39():
    configured = os.environ.get("TW_PY39")
    candidates = ([configured] if configured else []) + ["/usr/bin/python3", shutil.which("python3.9")]
    for executable in candidates:
        if executable and _version(executable) == (3, 9):
            return executable
    return None


def _fstring_problems(source, filename):
    """f-string expressions 3.9 cannot parse: a backslash, a '#', the enclosing quote, or a line break
    inside a single-quoted f-string. Only 3.12+ gives every {} expression its true position, so older
    interpreters skip this check; their own parser already rejects these lines."""
    if sys.version_info < (3, 12):
        return
    ranges, stack, comments = [], [], []
    for token in tokenize.generate_tokens(iter(source.splitlines(True)).__next__):
        kind = tokenize.tok_name[token.type]
        if kind == "FSTRING_START":
            stack.append((token.start, re.sub(r"^[a-zA-Z]*", "", token.string)))
        elif kind == "FSTRING_END" and stack:
            start, quote = stack.pop()
            ranges.append((start, token.end, quote))
        elif kind == "COMMENT":
            comments.append(token.start)
    found = {start[0] for start, end, _ in ranges for comment in comments if start < comment < end}
    lines = source.splitlines()
    for part in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(part, ast.FormattedValue):
            continue
        inner = ast.get_source_segment(source, part.value) or ""
        line = lines[part.value.lineno - 1]
        position = (part.value.lineno, len(line.encode("utf-8")[:part.value.col_offset].decode("utf-8", "ignore")))
        containing = [(end[0] - start[0], end[1] - start[1], quote) for start, end, quote in ranges
                      if start < position <= end]
        quote = min(containing)[2] if containing else ""
        if "\\" in inner or (quote and quote in inner) or (len(quote) == 1 and "\n" in inner):
            found.add(part.value.lineno)
    for line in sorted(found):
        yield filename, line


def _fallback_violations(files):
    problems = []
    forbidden_names = {"TypeAlias", "ParamSpec", "TypeVarTuple", "Unpack", "Self", "override",
                       "TypeGuard", "Required", "NotRequired", "LiteralString", "Never"}
    forbidden_calls = {"pairwise", "bit_count", "TaskGroup", "StrEnum", "ExceptionGroup", "anext", "aiter", "UTC"}
    for path in files:
        source = path.read_text(encoding="utf-8")
        try:  # feature_version rejects match, except*, type and [T] syntax that 3.9 lacks
            tree = ast.parse(source, filename=str(path), feature_version=(3, 9))
        except SyntaxError as exc:
            problems.append("{}:{} Python syntax: {}".format(path.relative_to(ROOT), exc.lineno, exc.msg))
            continue
        typing_names = set()
        typing_modules = set()
        for part in ast.walk(tree):
            if isinstance(part, ast.ImportFrom) and part.module == "typing":
                typing_names.update(alias.asname or alias.name for alias in part.names)
            elif isinstance(part, ast.Import):
                typing_modules.update(alias.asname or alias.name for alias in part.names
                                      if alias.name == "typing")
        for filename, line in _fstring_problems(source, str(path.relative_to(ROOT))):
            problems.append("{}:{} f-string expression 3.9 cannot parse".format(filename, line))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "UTC" and getattr(node.value, "id", "") in ("datetime", "dt"):
                problems.append("{}:{} Python 3.11+ datetime.UTC".format(path.relative_to(ROOT), node.lineno))
            if (isinstance(node, ast.ImportFrom) and node.module in ("typing", "datetime", "itertools", "enum", "asyncio")
                    and any(alias.name in forbidden_calls | forbidden_names for alias in node.names)):
                problems.append("{}:{} Python 3.10+ import".format(path.relative_to(ROOT), node.lineno))
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if name == "zip" and any(keyword.arg == "strict" for keyword in node.keywords):
                    problems.append("{}:{} zip(strict=)".format(path.relative_to(ROOT), node.lineno))
                if name in ("glob", "iglob") and any(keyword.arg == "root_dir" for keyword in node.keywords):
                    problems.append("{}:{} glob(root_dir=)".format(path.relative_to(ROOT), node.lineno))
                if name == "rmtree" and any(keyword.arg == "dir_fd" for keyword in node.keywords):
                    problems.append("{}:{} rmtree(dir_fd=)".format(path.relative_to(ROOT), node.lineno))
                if name == "TemporaryDirectory" and any(k.arg == "ignore_cleanup_errors" for k in node.keywords):
                    problems.append("{}:{} TemporaryDirectory(ignore_cleanup_errors=)".format(path.relative_to(ROOT), node.lineno))
                if name in forbidden_calls:
                    problems.append("{}:{} Python 3.10+ API {}".format(path.relative_to(ROOT), node.lineno, name))
                if name == "fromisoformat" and node.args and isinstance(node.args[0], ast.Constant):
                    value = node.args[0].value
                    if isinstance(value, str) and value.endswith("Z"):
                        problems.append("{}:{} fromisoformat Z input".format(path.relative_to(ROOT), node.lineno))
            if isinstance(node, ast.Name) and node.id in typing_names and node.id in forbidden_names:
                problems.append("{}:{} typing name {}".format(path.relative_to(ROOT), node.lineno, node.id))
            if (isinstance(node, ast.Attribute) and node.attr in forbidden_names and
                    isinstance(node.value, ast.Name) and node.value.id in typing_modules):
                problems.append("{}:{} typing name {}".format(path.relative_to(ROOT), node.lineno, node.attr))
            annotation = None
            if isinstance(node, ast.AnnAssign):
                annotation = node.annotation
            elif isinstance(node, ast.arg):
                annotation = node.annotation
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                annotation = node.returns
            if annotation is not None and any(isinstance(part, ast.BinOp) and isinstance(part.op, ast.BitOr)
                                              for part in ast.walk(annotation)):
                problems.append("{}:{} union annotation using |".format(path.relative_to(ROOT), node.lineno))
            if isinstance(node, ast.Attribute) and node.attr in ("removeprefix", "removesuffix"):
                continue  # These str methods are available starting in Python 3.9.
            if isinstance(node, ast.Attribute) and node.attr in ("chdir",):
                if isinstance(node.value, ast.Name) and node.value.id == "contextlib":
                    problems.append("{}:{} contextlib.chdir".format(path.relative_to(ROOT), node.lineno))
            if isinstance(node, ast.Call) and (getattr(node.func, "id", "") or getattr(node.func, "attr", "")) == "dataclass":
                if any(keyword.arg in ("slots", "kw_only") for keyword in node.keywords):
                    problems.append("{}:{} dataclass 3.10+ option".format(path.relative_to(ROOT), node.lineno))
        if re.search(r"(?m)^\s*(?:import|from)\s+tomllib\b", source):
            problems.append("{}: tomllib import".format(path.relative_to(ROOT)))
        tokens = list(tokenize.generate_tokens(iter(source.splitlines(True)).__next__))
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.type != tokenize.NAME or token.string != "with":
                index += 1
                continue
            following = index + 1
            while following < len(tokens) and tokens[following].type in (tokenize.NL, tokenize.NEWLINE,
                                                                           tokenize.INDENT, tokenize.DEDENT):
                following += 1
            if following >= len(tokens) or tokens[following].string != "(":
                index += 1
                continue
            depth = 0
            commas = 0
            closing = following
            for cursor in range(following, len(tokens)):
                part = tokens[cursor]
                if part.type != tokenize.OP:
                    continue
                if part.string == "(":
                    depth += 1
                elif part.string == ")":
                    depth -= 1
                    if depth == 0:
                        closing = cursor
                        break
                elif part.string == "," and depth == 1:
                    commas += 1
            if commas:
                problems.append("{}:{} parenthesized multiple with items".format(
                    path.relative_to(ROOT), token.start[0]))
            index = max(index + 1, closing + 1)
    return problems


class T96Python39Compatibility(unittest.TestCase):
    def test_fallback_catches_what_python39_cannot_parse(self):
        bad = r'''x = ["a"]
y = f"{chr(10).join(x) + '\n'}"
z = f"{x[0] + "b"}"
ok = f"{x!r:>{len(x)}} \n" + f'{x[0] + "b"}'
zh = "中文" + f"{x[0] + '\t'}"
c = f"{len(x) # n
}"
m = f"{len(
x)}"
t = f"""{len(
x)} {x[0] + "b"}"""
'''
        if sys.version_info >= (3, 12):
            self.assertEqual([line for _, line in _fstring_problems(bad, "bad.py")], [2, 3, 5, 6, 8])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read a mode-000 folder")
    def test_find_projects_skips_unreadable_folders_and_keeps_hidden_ones(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import tw
        with tempfile.TemporaryDirectory(prefix="tw-find-") as temp:
            root = Path(temp)
            for name in ("app", ".cfg/hid", "locked/inner"):
                (root / name / ".teamwork").mkdir(parents=True)
                (root / name / ".teamwork" / "state.json").write_text("{}")
            os.symlink("loop", str(root / "loop"))  # a self-looping link next to the projects
            os.symlink(str(root / "locked" / "inner"), str(root / "to-locked"))
            os.chmod(str(root / "locked"), 0)
            try:
                found = [str(path.relative_to(root.resolve())) for path in tw.find_projects(root)]
            finally:
                os.chmod(str(root / "locked"), 0o755)
        self.assertEqual(found, [".cfg/hid", "app"])

    def test_all_tracked_python_files_compile_and_tw_help_runs(self):
        files = sorted(path for path in ROOT.rglob("*.py") if ".git" not in path.parts)
        executable = _python39()
        with tempfile.TemporaryDirectory(prefix="tw-py39-") as temp:
            env = os.environ.copy()
            env["HOME"] = temp
            env["CLAUDE_CONFIG_DIR"] = str(Path(temp) / "claude-config")
            env["PYTHONPYCACHEPREFIX"] = str(Path(temp) / "pycache")
            if executable:
                compile_result = subprocess.run([executable, "-m", "py_compile"] + [str(path) for path in files],
                                                cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(compile_result.returncode, 0, compile_result.stderr)
            self.assertEqual(_fallback_violations(files), [])
            help_result = subprocess.run([executable or sys.executable, str(ROOT / "scripts" / "tw.py"), "--help"],
                                         cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("usage:", help_result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
