"""The code must produce exactly the topics produces.yaml lists.

AST scan of the shipped modules at the repo root (the image copies *.py to /app). Each module
belongs to one manifest key, the workload whose entrypoint runs it, and each key is compared
with its own modules' producer sites:
  - asterix-ingest: asterix_ingestor.py, run by the chart's ASTERIX workload with another
    command. It imports no sibling module, and reads the same KAFKA_TOPIC variable as
    dis_ingestor.py with a different default;
  - sensor-ingest: every other shipped module (dis_ingestor.py, the image CMD, and the
    modules it imports).
Not scanned:
  - tests/, tools/ (asterix_differential.py), examples/ -- the image does not run them;
  - dds_ingestor.py -- an alternate entrypoint the image carries but neither the image CMD
    nor the chart runs (see ALTERNATE_ENTRYPOINTS). If it is ever deployed it needs its own
    manifest key and an ENTRYPOINT_KEYS entry.

Producer call sites: `.send(`, `.send_and_wait(`, `.produce(`. There is no publish wrapper:
`_publish` and `_produce_spooled` in dis_ingestor.py end in `.produce(`. The spool replay
site receives its topic from a spool record (written from KAFKA_TOPIC), so it carries
`# produces:`. Every other site's topic must resolve statically (literal, module constant,
os.environ.get / os.getenv) or carry `# produces: <manifest entry>`.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import produces_manifest as pm  # noqa: E402

MANIFEST = pm.load(ROOT / "produces.yaml")
METHODS = {"send", "send_and_wait", "produce"}
WRAPPERS: set[str] = set()
ALTERNATE_ENTRYPOINTS = {"dds_ingestor.py"}
ENTRYPOINT_KEYS = {"asterix_ingestor.py": "asterix-ingest"}
DEFAULT_KEY = "sensor-ingest"
ANNOTATION = re.compile(r"#\s*produces:\s*(.+?)\s*$")
ENV = {}  # fixture env: every code default applies


def _env_template(call):
    """os.environ.get("X", "d") / os.getenv("X", "d") -> '${X:-d}', else None."""
    f = call.func
    ok = isinstance(f, ast.Attribute) and (
        (f.attr == "getenv" and isinstance(f.value, ast.Name) and f.value.id == "os")
        or (f.attr == "get" and isinstance(f.value, ast.Attribute) and f.value.attr == "environ"))
    if not ok or not call.args or not isinstance(call.args[0], ast.Constant):
        return None
    var = call.args[0].value
    if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        return f"${{{var}:-{call.args[1].value}}}"
    return f"${{{var}}}"


def _scan(root: Path = ROOT):
    """-> ({manifest key: set of topic templates}, [unresolvable sites], {file: site count})"""
    templates, bad, sites = {}, [], {}
    for path in sorted(root.glob("*.py")):
        if path.name in ALTERNATE_ENTRYPOINTS:
            continue
        mine = templates.setdefault(ENTRYPOINT_KEYS.get(path.name, DEFAULT_KEY), set())
        src = path.read_text(encoding="utf-8")
        lines = src.splitlines()
        tree = ast.parse(src)
        consts = {}
        for n in tree.body:
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                if isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
                    consts[n.targets[0].id] = n.value.value
                elif isinstance(n.value, ast.Call) and _env_template(n.value):
                    consts[n.targets[0].id] = _env_template(n.value)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if not ((isinstance(f, ast.Attribute) and f.attr in METHODS)
                    or (isinstance(f, ast.Name) and f.id in WRAPPERS)
                    or (isinstance(f, ast.Attribute) and f.attr in WRAPPERS)):
                continue
            sites[path.name] = sites.get(path.name, 0) + 1
            span = lines[max(node.lineno - 2, 0):node.end_lineno]
            note = next((m.group(1).strip("\"'") for m in map(ANNOTATION.search, span) if m), None)
            if note:
                mine.add(note)
                continue
            kw = {k.arg: k.value for k in node.keywords}
            arg = kw.get("topic") or (node.args[0] if node.args else None)
            got = None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                got = arg.value
            elif isinstance(arg, ast.Name):
                got = consts.get(arg.id)
            elif isinstance(arg, ast.Call):
                got = _env_template(arg)
            if got:
                mine.add(got)
            else:
                bad.append(f"{path.name}:{node.lineno}")
    return templates, bad, sites


def test_code_produces_exactly_the_manifest():
    templates, bad, sites = _scan()
    assert sites, "no producer call sites found: the scan is not looking at the code"
    assert not bad, ("unresolvable producer call sites (annotate with '# produces: <entry>'): "
                     + ", ".join(bad))
    assert set(templates) == set(MANIFEST), (
        f"scanned workloads {sorted(templates)} differ from the manifest's {sorted(MANIFEST)}")
    msg = []
    for key in sorted(MANIFEST):
        got = {pm.expand(t, ENV) for t in templates[key]}
        declared = {pm.expand(t, ENV) for t in MANIFEST[key]["topics"]}
        msg += [f"{key}: manifest lists a topic the code does not produce: {t}"
                for t in sorted(declared - got)]
        msg += [f"{key}: code produces a topic the manifest does not list: {t}"
                for t in sorted(got - declared)]
    assert not msg, "\n".join(msg)


def test_each_workload_writes_only_its_own_raw_topic():
    """The two entrypoints share the KAFKA_TOPIC variable; with it unset each must fall back
    to its own topic, so a pod missing the env can never write the other format's topic."""
    templates, _, _ = _scan()
    assert {pm.expand(t, ENV) for t in templates["sensor-ingest"]} == {"ingress-dis-raw"}
    assert {pm.expand(t, ENV) for t in templates["asterix-ingest"]} == {"ingress-asterix-raw"}


def test_manifest_is_exactly_the_sensor_ingest_image():
    assert set(MANIFEST) == {"sensor-ingest", "asterix-ingest"}
    assert {w["image"] for w in MANIFEST.values()} == {"openddil/sensor-ingest"}
