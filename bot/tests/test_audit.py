from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from audit_dependencies import check


@pytest.fixture
def report(tmp_path):
    (tmp_path / "charts.py").write_text("import matplotlib")
    return {"dependencies": [{"name": "pillow", "version": "13.0.0", "vulns": [
        {"id": "CVE-2026-137940", "fix_versions": []}]}]}


def test_only_unfixed_image_math_finding(report, tmp_path, capsys):
    assert check(report, 1, tmp_path)
    assert "::warning::" in capsys.readouterr().out
    (tmp_path / "extra.py").write_text("from PIL import ImageMath")
    assert not check(report, 1, tmp_path)


@pytest.mark.parametrize("field,value", [
    ("version", "12.0.0"), ("name", "other"), ("skip_reason", "unknown"),
    ("id", "CVE-OTHER"), ("fix_versions", ["13.1.0"]),
])
def test_exception_scope(report, tmp_path, field, value):
    dep = report["dependencies"][0]
    target = dep["vulns"][0] if field in ("id", "fix_versions") else dep
    target[field] = value
    assert not check(report, 1, tmp_path)


def test_extra_finding_or_failed_tool_blocks(report, tmp_path):
    assert not check(report, 2, tmp_path)
    issues = report["dependencies"][0]["vulns"]
    issues.append({"id": "CVE-OTHER", "fix_versions": []})
    assert not check(report, 1, tmp_path)
    issues.clear()
    assert not check(report, 1, tmp_path)
    assert check(report, 0, tmp_path)
