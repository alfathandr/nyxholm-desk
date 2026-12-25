"""Copy hygiene: teks yang tampil ke pengguna atau masuk prompt tidak boleh memuat
em dash (U+2014) atau en dash (U+2013).

Komentar dan docstring dibiarkan. Rentang angka memakai tanda hubung biasa.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
BANNED = ("—", "–")

# Pola regex parser yang memang menerima dash dari teks masukan (bukan teks keluaran).
PARSER_ALLOWLIST = (
    "(?P<day>",  # economic_calendar: rentang hari pada HTML sumber
    "[–—\\-]",  # autopilot_context: parser rentang harga dari balasan AI
)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _violations_in_python(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docs = _docstring_nodes(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if id(node) in docs or not any(ch in node.value for ch in BANNED):
            continue
        if any(marker in node.value for marker in PARSER_ALLOWLIST):
            continue
        rel = path.relative_to(APP_DIR.parent)
        found.append(f"{rel}:{node.lineno}: {node.value[:80]!r}")
    return found


def test_no_em_or_en_dash_in_user_facing_or_prompt_strings() -> None:
    violations: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        violations.extend(_violations_in_python(path))
    msg = "Ganti U+2014/U+2013 dengan koma, titik, titik dua, atau tanda hubung biasa:\n"
    assert not violations, msg + "\n".join(violations)


def test_no_em_or_en_dash_in_strategy_seed_prompts() -> None:
    seed_dir = APP_DIR / "strategies" / "seed"
    violations: list[str] = []
    for path in sorted(seed_dir.rglob("*")):
        if not path.is_file() or path.suffix not in {".md", ".json", ".txt", ".yaml", ".yml"}:
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if any(ch in line for ch in BANNED):
                violations.append(f"{path.relative_to(APP_DIR.parent)}:{lineno}")
    assert not violations, "Dash panjang pada seed strategi:\n" + "\n".join(violations)
