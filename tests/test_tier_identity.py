"""The tier identity is required: no default, refuse to start without it."""
from __future__ import annotations

import ast
import logging
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import tier_identity  # noqa: E402
from tier_identity import EDGE_VAR, REGION_VAR, TierIdentityMissing  # noqa: E402


def test_both_unset():
    with pytest.raises(TierIdentityMissing) as ei:
        tier_identity.read_tier_identity({})
    msg = str(ei.value)
    assert EDGE_VAR in msg and REGION_VAR in msg
    assert msg.index(EDGE_VAR) < msg.index(REGION_VAR)


def test_region_unset():
    with pytest.raises(TierIdentityMissing) as ei:
        tier_identity.read_tier_identity({EDGE_VAR: "e1"})
    msg = str(ei.value)
    assert REGION_VAR in msg
    assert EDGE_VAR not in msg


def test_edge_blank():
    with pytest.raises(TierIdentityMissing) as ei:
        tier_identity.read_tier_identity({EDGE_VAR: "   ", REGION_VAR: "r1"})
    msg = str(ei.value)
    assert EDGE_VAR in msg
    assert REGION_VAR not in msg


def test_both_set_stripped():
    env = {EDGE_VAR: "  e1 ", REGION_VAR: " r1  "}
    assert tier_identity.read_tier_identity(env) == ("e1", "r1")


def test_require_refuses(caplog):
    log = logging.getLogger("tier_identity_test")
    with caplog.at_level(logging.DEBUG, logger=log.name):
        with pytest.raises(SystemExit) as ei:
            tier_identity.require_tier_identity("some_component", log, {})
    assert ei.value.code == 1
    crit = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(crit) == 1
    text = crit[0].getMessage()
    assert "some_component" in text and "Refusing to start" in text


def test_require_returns_pair(caplog):
    log = logging.getLogger("tier_identity_test")
    env = {EDGE_VAR: "e1", REGION_VAR: "r1"}
    with caplog.at_level(logging.DEBUG, logger=log.name):
        assert tier_identity.require_tier_identity("c", log, env) == ("e1", "r1")
    assert not [r for r in caplog.records if r.levelno == logging.CRITICAL]


def _is_getenv_empty(node: ast.AST, name: str) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "getenv"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
        and len(node.args) == 2
        and isinstance(node.args[0], ast.Constant) and node.args[0].value == name
        and isinstance(node.args[1], ast.Constant) and node.args[1].value == ""
    )


@pytest.mark.parametrize("fname", ["dis_ingestor.py", "asterix_ingestor.py"])
def test_ingestor_source(fname):
    tree = ast.parse((_ROOT / fname).read_text(encoding="utf-8"))

    for var in (EDGE_VAR, REGION_VAR):
        assigns = [
            n for n in tree.body
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == var for t in n.targets)
        ]
        assert len(assigns) == 1, var
        assert _is_getenv_empty(assigns[0].value, var), var

    runs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run"]
    assert len(runs) == 1
    body = list(runs[0].body)
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    body = [n for n in body if not isinstance(n, ast.Global)]
    first = body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
    func = first.value.func
    assert isinstance(func, ast.Attribute) and func.attr == "require_tier_identity"
    assert isinstance(func.value, ast.Name) and func.value.id == "tier_identity"
