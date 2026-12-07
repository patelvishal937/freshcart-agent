"""Static checks that stop failure C (keyword rules) and /mock calls from creeping back in."""

import ast
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1] / "agent"
DECISION_FILES = ["planner.py", "approval.py", "payment.py"]
USER_TEXT_NAMES = {"message", "reply", "text", "brief", "answer"}
STRING_TESTS = {"lower", "upper", "startswith", "endswith", "find", "count", "casefold", "split"}


def test_no_keyword_rules_in_decision_code():
    for name in DECISION_FILES:
        tree = ast.parse((AGENT / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert "re" not in modules, f"{name} imports re"
            if isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                sides = [node.left, *node.comparators]
                assert not any(isinstance(s, ast.Name) and s.id in USER_TEXT_NAMES for s in sides), \
                    f"{name}:{node.lineno} tests user text with `in`"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in STRING_TESTS:
                target = node.func.value
                assert not (isinstance(target, ast.Name) and target.id in USER_TEXT_NAMES), \
                    f"{name}:{node.lineno} string-tests user text"


def _code_strings(tree):
    """String constants in code, leaving out docstrings (which may talk about /mock/*)."""
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in docstrings]


def test_agent_never_imports_mock_client_or_builds_mock_urls():
    for path in AGENT.glob("*.py"):
        tree = ast.parse(path.read_text())
        imports = [getattr(n, "module", "") or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        assert not any("mock_client" in m for m in imports), path.name
        allowed = {"/mock"} if path.name == "site_profile.py" else set()  # the prefix the browser blocks
        for value in _code_strings(tree):
            assert "/mock" not in value or value in allowed, f"{path.name}: {value!r}"


def test_only_payment_code_calls_pay():
    for path in AGENT.glob("*.py"):
        if path.name in ("payment.py", "browser.py"):
            continue
        assert ".pay(" not in path.read_text(), path.name
