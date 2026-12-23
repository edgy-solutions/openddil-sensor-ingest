"""The tier identity is required: no default, refuse to start without it."""
from __future__ import annotations

import ast
import logging
import os
import subprocess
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


def _is_stripped_getenv_empty(node: ast.AST, name: str) -> bool:
    """`os.getenv(name, "").strip()`: no default, and trimmed as the check trims."""
    return (
        isinstance(node, ast.Call)
        and not node.args and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "strip"
        and _is_getenv_empty(node.func.value, name)
    )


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
        assert _is_stripped_getenv_empty(assigns[0].value, var), var

    runs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run"]
    assert len(runs) == 1
    body = list(runs[0].body)
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    body = [n for n in body if not isinstance(n, ast.Global)]
    first = body[0]
    # The first statement both runs the check and keeps its trimmed result:
    # `OPENDDIL_EDGE_ID, OPENDDIL_REGION_ID = tier_identity.require_tier_identity(...)`.
    assert isinstance(first, ast.Assign) and isinstance(first.value, ast.Call)
    func = first.value.func
    assert isinstance(func, ast.Attribute) and func.attr == "require_tier_identity"
    assert isinstance(func.value, ast.Name) and func.value.id == "tier_identity"
    assert len(first.targets) == 1 and isinstance(first.targets[0], ast.Tuple)
    assert [e.id for e in first.targets[0].elts] == [EDGE_VAR, REGION_VAR]
    declared = {name for n in runs[0].body if isinstance(n, ast.Global) for name in n.names}
    assert {EDGE_VAR, REGION_VAR} <= declared


@pytest.mark.parametrize("module, needs", [
    ("dis_ingestor", ("opendis", "confluent_kafka", "prometheus_client")),
    ("asterix_ingestor", ("asterix4py", "confluent_kafka", "prometheus_client")),
])
def test_padded_identity_is_stamped_trimmed(module, needs):
    """A padded value passes the check, so the records must carry it trimmed.
    Imported in a child process: the constants are read at import."""
    for dep in needs:
        pytest.importorskip(dep)
    env = dict(os.environ)
    env[EDGE_VAR], env[REGION_VAR] = "  e1 ", "\tr1\n"
    code = (f"import {module} as m; "
            "print(repr((m.OPENDDIL_EDGE_ID, m.OPENDDIL_REGION_ID)))")
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == repr(("e1", "r1"))


# Run in a child: every bind is made to announce itself and fail, so no port
# is ever opened by this test.
_NO_BIND_CHILD = """
import socket, sys
def _bind(self, *a, **k):
    print("BIND", flush=True)
    raise OSError("bind refused by the test")
socket.socket.bind = _bind
import {module} as m
try:
    m.run()
except SystemExit as exc:
    print("exit", exc.code, flush=True)
except BaseException as exc:
    print("raised", type(exc).__name__, flush=True)
"""


def _run_without_binding(module, edge, region):
    env = dict(os.environ)
    env[EDGE_VAR], env[REGION_VAR] = edge, region
    out = subprocess.run(
        [sys.executable, "-c", _NO_BIND_CHILD.format(module=module)],
        cwd=_ROOT, env=env, capture_output=True, text=True, timeout=60)
    return out.stdout.split("\n"), out.stderr[-2000:]


@pytest.mark.parametrize("module, needs", [
    ("dis_ingestor", ("opendis", "confluent_kafka", "prometheus_client")),
    ("asterix_ingestor", ("asterix4py", "confluent_kafka", "prometheus_client")),
])
def test_run_exits_before_any_bind_without_a_tier_identity(module, needs):
    for dep in needs:
        pytest.importorskip(dep)
    lines, err = _run_without_binding(module, "  ", "")
    assert "exit 1" in lines, err
    assert "BIND" not in lines, err
    # The same child with an identity does reach a bind, so the check above
    # would see one.
    lines, err = _run_without_binding(module, "e1", "r1")
    assert "BIND" in lines, err
