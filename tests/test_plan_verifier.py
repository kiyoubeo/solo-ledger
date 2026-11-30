"""Unit tests for Development Plan & Architecture Spec Traceability Verifier."""

import pytest

from sololedger.plan_verifier import (
    bump_project_version,
    parse_development_plan,
    parse_semver,
    read_repo_version_manifests,
    verify_plan_traceability,
)


def test_parse_development_plan_structure():
    parsed = parse_development_plan()
    assert parsed["missing_sections"] == []
    assert len(parsed["phases"]) == 12
    assert parsed["phases"][0]["phase"] == "Phase 1"
    assert parsed["phases"][0]["is_completed"] is True
    assert parsed["phases"][5]["phase"] == "Phase 6"
    assert parsed["phases"][5]["is_completed"] is True
    assert parsed["phases"][6]["phase"] == "Phase 7"
    assert parsed["phases"][6]["is_completed"] is True
    assert parsed["phases"][7]["phase"] == "Phase 8"
    assert parsed["phases"][7]["is_completed"] is True
    assert parsed["phases"][8]["phase"] == "Phase 9"
    assert parsed["phases"][8]["is_completed"] is True
    assert parsed["phases"][9]["phase"] == "Phase 10"
    assert parsed["phases"][9]["is_completed"] is True
    assert parsed["phases"][10]["phase"] == "Phase 11"
    assert parsed["phases"][10]["is_completed"] is True
    assert parsed["phases"][11]["phase"] == "Phase 12"
    assert parsed["phases"][11]["is_completed"] is True


def test_verify_plan_traceability_passes_on_current_repo():
    report = verify_plan_traceability()
    assert report["passed"] is True, f"Plan traceability errors: {report['errors']}"
    assert "Phase 1" in report["completed_phases"]
    assert "Phase 2" in report["completed_phases"]
    assert "Phase 3" in report["completed_phases"]
    assert "Phase 4" in report["completed_phases"]
    assert "Phase 8" in report["completed_phases"]
    assert "Phase 9" in report["completed_phases"]
    assert "Phase 10" in report["completed_phases"]
    assert "Phase 11" in report["completed_phases"]
    assert "Phase 12" in report["completed_phases"]
    assert report["upcoming_phases"] == []
    assert report["next_phase"] is None


def test_verify_plan_detects_missing_deliverable(tmp_path):
    # Create a fake plan claiming a non-existent deliverable `missing_module_xyz.py` is required in Phase 1
    real_plan = parse_development_plan()["path"]
    with open(real_plan, "r", encoding="utf-8") as f:
        text = f.read()

    old_str = "`db.py`, `sms_parser.py`"
    new_str = "`db.py`, `missing_module_xyz.py`, `sms_parser.py`"
    tampered = text.replace(old_str, new_str)
    fake_plan_file = tmp_path / "DEVELOPMENT_PLAN.md"
    fake_plan_file.write_text(tampered, encoding="utf-8")

    report = verify_plan_traceability(plan_path=fake_plan_file)
    assert report["passed"] is False
    assert any("missing_module_xyz.py" in err for err in report["errors"])


def test_semver_bump_and_manifest_sync_in_isolated_repo(tmp_path):
    assert parse_semver("1.5.0") == (1, 5, 0)
    assert parse_semver("v1.5.12") == (1, 5, 12)
    with pytest.raises(ValueError):
        parse_semver("1.5")

    init_py = tmp_path / "src" / "sololedger" / "__init__.py"
    init_py.parent.mkdir(parents=True)
    init_py.write_text('__version__ = "1.5.0"\n', encoding="utf-8")

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "sololedger"\nversion = "1.5.0"\n', encoding="utf-8")

    cloudrun = tmp_path / "deploy" / "cloudrun.yaml"
    cloudrun.parent.mkdir(parents=True)
    cloudrun.write_text(
        "image: asia-northeast3-docker.pkg.dev/PID/sololedger/sololedger-api:v1.5.0\n",
        encoding="utf-8",
    )

    gradle = tmp_path / "android" / "app" / "build.gradle.kts"
    gradle.parent.mkdir(parents=True)
    gradle.write_text('  versionCode = 1\n  versionName = "1.1.0"\n', encoding="utf-8")

    res_patch = bump_project_version(bump="patch", repo_root=tmp_path, include_android=True)
    assert res_patch["previous_version"] == "1.5.0"
    assert res_patch["new_version"] == "1.5.1"
    assert res_patch["android_version_code"] == 2

    manifests = read_repo_version_manifests(tmp_path)
    assert manifests["init_version"] == "1.5.1"
    assert manifests["pyproject_version"] == "1.5.1"
    assert manifests["cloudrun_version"] == "1.5.1"
    assert manifests["android_version_code"] == 2
    assert manifests["android_version_name"] == "1.5.1"

    res_minor = bump_project_version(bump="minor", repo_root=tmp_path)
    assert res_minor["new_version"] == "1.6.0"

    res_major = bump_project_version(bump="major", repo_root=tmp_path)
    assert res_major["new_version"] == "2.0.0"

