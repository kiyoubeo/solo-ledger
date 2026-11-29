"""Development Plan & Architecture Spec Traceability Verifier for SoloLedger Harness."""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sololedger import __version__
from sololedger.api import app
from sololedger.config import PROJECT_ROOT

PHASE_TEST_MAPPING = {
    "Phase 1": [
        "tests/test_schema.py",
        "tests/test_sms_parser.py",
        "tests/test_tax_engine.py",
        "tests/test_reconciler.py",
        "tests/test_api_webhook.py",
    ],
    "Phase 2": ["tests/test_nts_client.py"],
    "Phase 3": ["tests/test_ocr_and_bot.py", "tests/test_receipt_dataset.py"],
    "Phase 4": ["tests/test_import_export.py"],
    "Phase 5": ["tests/test_e2e_lifecycle.py", "tests/test_nas_sync.py"],
    "Phase 6": ["tests/test_mobile_api.py"],
    "Phase 7": ["tests/test_desktop_app.py"],
    "Phase 8": ["tests/test_workflow_graph.py", "tests/test_graph_engineering.py"],
    "Phase 9": ["tests/test_cloud_storage.py"],
    "Phase 10": ["tests/test_bq_graph.py"],
}

REQUIRED_PLAN_SECTIONS = [
    "1. 개발 목표 및 핵심 원칙",
    "2. 전체 개발 단계(Phase) 로드맵",
    "3. 단계별 상세 개발 명세 및 검증 계획",
    "4. 디렉토리 및 모듈 확장 설계도",
    "5. 하네스 엔지니어링 완료 기준",
]


def _get_registered_api_routes() -> List[str]:
    """Return list of 'METHOD /path' strings registered in the FastAPI app."""
    routes = []
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if methods and path:
            for m in methods:
                routes.append(f"{m.upper()} {path}")
    return routes


def parse_development_plan(plan_path: Optional[Path] = None) -> Dict[str, Any]:
    """Parse docs/DEVELOPMENT_PLAN.md into structured phase roadmap and section metadata."""
    target_path = plan_path or (PROJECT_ROOT / "docs" / "DEVELOPMENT_PLAN.md")
    if not target_path.exists():
        raise FileNotFoundError(f"Development plan not found: {target_path}")

    content = target_path.read_text(encoding="utf-8")
    missing_sections = [s for s in REQUIRED_PLAN_SECTIONS if s not in content]

    # Parse roadmap table rows: | **Phase X** | `vX.Y.Z` | scope | deliverables | effort | status |
    row_pattern = re.compile(
        r"\|\s*\*\*(Phase\s+\d+)\*\*\s*\|\s*`v?([0-9.]+)`\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|"
    )
    phases = []
    for match in row_pattern.finditer(content):
        phase_name, version_str, scope, deliverables_raw, effort, status_raw = [
            g.strip() for g in match.groups()
        ]
        deliverables = [
            d.strip(" `")
            for d in re.findall(r"`([^`]+)`", deliverables_raw)
            if d.strip(" `")
        ]
        is_completed = "완료" in status_raw

        # Extract detailed section for this phase to inspect promised API endpoints
        sec_pattern = re.compile(
            rf"###\s+{re.escape(phase_name)}:[\s\S]*?(?=\n###\s+Phase\s+\d+:|\n##\s+4\.|\Z)"
        )
        sec_match = sec_pattern.search(content)
        sec_text = sec_match.group(0) if sec_match else ""
        endpoints = re.findall(
            r"`((?:GET|POST|PUT|DELETE|PATCH)\s+/[a-zA-Z0-9_\-/{}]+)", sec_text
        )

        phases.append(
            {
                "phase": phase_name,
                "version": version_str,
                "scope": scope,
                "deliverables": deliverables,
                "effort": effort,
                "status": status_raw,
                "is_completed": is_completed,
                "documented_endpoints": endpoints,
                "expected_tests": PHASE_TEST_MAPPING.get(phase_name, []),
            }
        )

    return {
        "path": str(target_path),
        "missing_sections": missing_sections,
        "phases": phases,
    }


def parse_semver(version_str: str) -> Tuple[int, int, int]:
    """Parse a 'X.Y.Z' or 'vX.Y.Z' semantic version string into an integer 3-tuple."""
    cleaned = version_str.strip().lstrip("vV")
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", cleaned)
    if not match:
        raise ValueError(f"Invalid semantic version '{version_str}' (expected X.Y.Z)")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def read_repo_version_manifests(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Read version declarations across __init__.py, pyproject.toml, cloudrun.yaml, and Android Gradle."""
    root = repo_root or PROJECT_ROOT
    init_file = root / "src" / "sololedger" / "__init__.py"
    pyproject_file = root / "pyproject.toml"
    cloudrun_file = root / "deploy" / "cloudrun.yaml"
    android_gradle = root / "android" / "app" / "build.gradle.kts"

    init_ver = __version__
    if init_file.exists():
        m_init = re.search(
            r'^__version__\s*=\s*["\']([^"\']+)["\']',
            init_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if m_init:
            init_ver = m_init.group(1).strip()

    pyproject_ver: Optional[str] = None
    if pyproject_file.exists():
        m_py = re.search(
            r'^version\s*=\s*["\']([^"\']+)["\']',
            pyproject_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if m_py:
            pyproject_ver = m_py.group(1).strip()

    cloudrun_ver: Optional[str] = None
    if cloudrun_file.exists():
        m_cr = re.search(
            r"sololedger-api:v(\d+\.\d+\.\d+)",
            cloudrun_file.read_text(encoding="utf-8"),
        )
        if m_cr:
            cloudrun_ver = m_cr.group(1).strip()

    android_code: Optional[int] = None
    android_name: Optional[str] = None
    if android_gradle.exists():
        gradle_text = android_gradle.read_text(encoding="utf-8")
        m_code = re.search(r"versionCode\s*=\s*(\d+)", gradle_text)
        m_name = re.search(r'versionName\s*=\s*"([^"]+)"', gradle_text)
        if m_code:
            android_code = int(m_code.group(1))
        if m_name:
            android_name = m_name.group(1).strip()

    return {
        "init_version": init_ver,
        "pyproject_version": pyproject_ver,
        "cloudrun_version": cloudrun_ver,
        "android_version_code": android_code,
        "android_version_name": android_name,
    }


def bump_project_version(
    bump: str = "patch",
    repo_root: Optional[Path] = None,
    include_android: bool = False,
) -> Dict[str, Any]:
    """Increment SoloLedger semantic version and synchronize all deployment manifests."""
    normalized = bump.strip().lower()
    if normalized not in ("patch", "minor", "major"):
        raise ValueError(f"Unsupported bump level '{bump}' (expected patch, minor, or major)")

    root = repo_root or PROJECT_ROOT
    manifests = read_repo_version_manifests(root)
    old_version = manifests["init_version"]
    major, minor, patch = parse_semver(old_version)

    if normalized == "patch":
        new_version = f"{major}.{minor}.{patch + 1}"
    elif normalized == "minor":
        new_version = f"{major}.{minor + 1}.0"
    else:
        new_version = f"{major + 1}.0.0"

    updated_files: List[str] = []

    init_file = root / "src" / "sololedger" / "__init__.py"
    if init_file.exists():
        orig = init_file.read_text(encoding="utf-8")
        replaced = re.sub(
            r'^(__version__\s*=\s*["\'])([^"\']+)(["\'])',
            rf"\g<1>{new_version}\g<3>",
            orig,
            count=1,
            flags=re.MULTILINE,
        )
        if replaced != orig:
            init_file.write_text(replaced, encoding="utf-8")
            updated_files.append("src/sololedger/__init__.py")

    pyproject_file = root / "pyproject.toml"
    if pyproject_file.exists():
        orig = pyproject_file.read_text(encoding="utf-8")
        replaced = re.sub(
            r'^(version\s*=\s*["\'])([^"\']+)(["\'])',
            rf"\g<1>{new_version}\g<3>",
            orig,
            count=1,
            flags=re.MULTILINE,
        )
        if replaced != orig:
            pyproject_file.write_text(replaced, encoding="utf-8")
            updated_files.append("pyproject.toml")

    cloudrun_file = root / "deploy" / "cloudrun.yaml"
    if cloudrun_file.exists():
        orig = cloudrun_file.read_text(encoding="utf-8")
        replaced = re.sub(
            r"(sololedger-api:v)(\d+\.\d+\.\d+)",
            rf"\g<1>{new_version}",
            orig,
        )
        if replaced != orig:
            cloudrun_file.write_text(replaced, encoding="utf-8")
            updated_files.append("deploy/cloudrun.yaml")

    new_android_code = manifests["android_version_code"]
    android_gradle = root / "android" / "app" / "build.gradle.kts"
    if include_android and android_gradle.exists():
        orig = android_gradle.read_text(encoding="utf-8")
        next_code = (manifests["android_version_code"] or 1) + 1
        replaced = re.sub(r"(versionCode\s*=\s*)\d+", rf"\g<1>{next_code}", orig, count=1)
        replaced = re.sub(
            r'(versionName\s*=\s*")[^"]+(")',
            rf"\g<1>{new_version}\g<2>",
            replaced,
            count=1,
        )
        if replaced != orig:
            android_gradle.write_text(replaced, encoding="utf-8")
            updated_files.append("android/app/build.gradle.kts")
            new_android_code = next_code

    return {
        "previous_version": old_version,
        "new_version": new_version,
        "bump": normalized,
        "updated_files": updated_files,
        "android_version_code": new_android_code,
    }


def verify_plan_traceability(
    repo_root: Optional[Path] = None, plan_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Verify that docs/DEVELOPMENT_PLAN.md is structurally valid and 100% consistent
    with implemented modules, tests, FastAPI routes, and synchronized package versions.
    """
    root = repo_root or PROJECT_ROOT
    spec_path = root / "docs" / "ARCHITECTURE_SPEC.md"
    errors: List[str] = []

    if not spec_path.exists():
        errors.append("Missing architecture specification: docs/ARCHITECTURE_SPEC.md")

    parsed = parse_development_plan(plan_path or (root / "docs" / "DEVELOPMENT_PLAN.md"))
    if parsed["missing_sections"]:
        errors.append(
            f"Missing required sections in DEVELOPMENT_PLAN.md: {parsed['missing_sections']}"
        )

    phases = parsed["phases"]
    if len(phases) < 5:
        errors.append(f"Expected 5 phases in roadmap table, found {len(phases)}")

    registered_routes = set(_get_registered_api_routes())
    completed_phases = [p for p in phases if p["is_completed"]]
    upcoming_phases = [p for p in phases if not p["is_completed"]]
    next_phase = upcoming_phases[0] if upcoming_phases else None

    for p in completed_phases:
        p_name = p["phase"]
        # 1. Check deliverable files exist
        for deliv in p["deliverables"]:
            candidate_paths = [
                root / deliv,
                root / "src" / "sololedger" / deliv,
            ]
            if not any(cp.exists() for cp in candidate_paths):
                errors.append(f"[{p_name}] Missing declared deliverable file: {deliv}")

        # 2. Check expected test files exist
        for test_rel in p["expected_tests"]:
            test_file = root / test_rel
            if not test_file.exists():
                errors.append(f"[{p_name}] Missing required test suite: {test_rel}")

        # 3. Check documented API endpoints are registered in FastAPI app
        for ep in p["documented_endpoints"]:
            if ep not in registered_routes:
                errors.append(
                    f"[{p_name}] Documented API endpoint '{ep}' is not registered in FastAPI app"
                )

    # 4. Verify semantic version progression (>= latest completed phase) and manifest sync
    manifests = read_repo_version_manifests(root)
    active_version = manifests["init_version"]
    try:
        active_semver = parse_semver(active_version)
    except ValueError as exc:
        errors.append(str(exc))
        active_semver = (0, 0, 0)

    if completed_phases and active_semver != (0, 0, 0):
        latest_phase = completed_phases[-1]["phase"]
        latest_completed_version = completed_phases[-1]["version"]
        min_semver = parse_semver(latest_completed_version)
        if active_semver < min_semver:
            errors.append(
                f"Version regression: sololedger.__version__ is '{active_version}', "
                f"which is older than latest completed phase ({latest_phase}: '{latest_completed_version}')"
            )
        if next_phase is not None:
            ceiling_semver = parse_semver(next_phase["version"])
            if active_semver >= ceiling_semver:
                errors.append(
                    f"Version mismatch: sololedger.__version__ is '{active_version}', "
                    f"which reaches incomplete {next_phase['phase']} ('{next_phase['version']}')"
                )

    if manifests["pyproject_version"] is not None and manifests["pyproject_version"] != active_version:
        errors.append(
            f"Manifest version drift: pyproject.toml has '{manifests['pyproject_version']}' "
            f"!= __init__.py '{active_version}'"
        )
    if manifests["cloudrun_version"] is not None and manifests["cloudrun_version"] != active_version:
        errors.append(
            f"Manifest version drift: deploy/cloudrun.yaml has ':v{manifests['cloudrun_version']}' "
            f"!= __init__.py '{active_version}'"
        )

    return {
        "passed": len(errors) == 0,
        "package_version": active_version,
        "completed_phases": [p["phase"] for p in completed_phases],
        "upcoming_phases": [p["phase"] for p in upcoming_phases],
        "next_phase": next_phase,
        "registered_routes_count": len(registered_routes),
        "errors": errors,
    }
