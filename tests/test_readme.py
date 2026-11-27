import json
import pathlib
import textwrap

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
README = REPO_ROOT / "README.rst"


def _python_blocks(path):
    """Return the code of all ``.. code:: python`` blocks of a reStructuredText file."""
    blocks = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.strip() != ".. code:: python":
            continue
        block = []
        for body_line in lines[i + 1 :]:
            if body_line.strip() and not body_line.startswith(" "):
                break
            block.append(body_line)
        blocks.append(textwrap.dedent("\n".join(block)).strip())
    return blocks


def _run_block(marker, tmp_path, monkeypatch):
    code = next(block for block in _python_blocks(README) if marker in block)
    monkeypatch.chdir(tmp_path)
    namespace = {}
    exec(compile(code, "README.rst", "exec"), namespace)
    return namespace["ean"]


def test_readme_json_example_matches_tespy_example(tmp_path, monkeypatch):
    ean = _run_block("__datapath__", tmp_path, monkeypatch)
    reference = json.loads((REPO_ROOT / "examples/exergy_analysis/heatpump/hp_tespy.json").read_text())
    assert ean.epsilon == pytest.approx(reference["system_results"]["epsilon"], rel=1e-6)


def test_readme_code_matches_docs():
    assert _python_blocks(README) == _python_blocks(REPO_ROOT / "docs" / "introduction.rst")
