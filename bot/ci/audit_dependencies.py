"""Keep the complete pip-audit report visible, including the temporary Pillow finding."""
import json
from pathlib import Path
import subprocess
import sys


def check(report, status, source):
    if status not in (0, 1) or not report["dependencies"]:
        return False
    findings = []
    for package in report["dependencies"]:
        if "skip_reason" in package:
            return False
        for issue in package["vulns"]:
            findings.append((package, issue))
    if not findings:
        return status == 0
    if status != 1 or len(findings) != 1:
        return False
    package, issue = findings[0]
    # https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9
    # Matplotlib renders our own numeric telemetry. No ImageMath or image uploads.
    if not (package["name"].lower() == "pillow" and package["version"] == "13.0.0"
            and issue["id"] == "CVE-2026-137940" and issue["fix_versions"] == []):
        return False
    files = list(source.rglob("*.py"))
    if not files or any("imagemath" in p.read_text(encoding="utf-8").lower() for p in files):
        return False
    print("::warning::Pillow 13.0.0 CVE-2026-137940 remains open. "
          "ImageMath is unused. Remove this exception when a fix is published.")
    return True


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    audit = subprocess.run(
        [sys.executable, "-m", "pip_audit", "-r", str(root / "deploy/windows/requirements.txt"),
         "--strict", "--format=json", "--progress-spinner=off"],
        stdout=subprocess.PIPE, check=False,
    )
    report = json.loads(audit.stdout)
    for package in report["dependencies"]:
        for issue in package.get("vulns", []):
            print(package["name"], package["version"], issue["id"], "fixes:", issue["fix_versions"])
    sys.exit(0 if check(report, audit.returncode, root / "bot/src") else 1)
