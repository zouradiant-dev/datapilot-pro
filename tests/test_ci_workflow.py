"""CI failure preservation and isolated profile; never contacts GitHub or a provider."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from p10a_fixtures import rehearsal_profiles
from reporting_fixtures import validate_environment


@pytest.fixture
def workflow():
    path = Path(__file__).parents[1] / ".github/workflows/test.yml"
    # BaseLoader preserves 'on' and boolean spellings under YAML 1.1 parsers.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_both_matrix_versions_finish_without_fail_fast(workflow):
    job = workflow["jobs"]["checks"]
    assert job["strategy"]["matrix"]["python"] == ["3.11", "3.13"]
    assert job["strategy"]["fail-fast"] == "false"
    assert workflow["on"] == ["push", "pull_request"]


def test_ci_roles_use_same_disposable_database_and_no_model_key(workflow):
    job = workflow["jobs"]["checks"]
    assert validate_environment(job["env"]).llm_mode == "fake"
    assert job["env"]["DATAPILOT_API_KEY"] == ""
    assert job["env"]["DATAPILOT_RUN_LIVE_TESTS"] == "0"
    assert job["env"]["DATAPILOT_P7_ISOLATED"] == "1"
    assert "DATAPILOT_RUN_P10A_TESTS" not in job["env"]
    assert "DATAPILOT_RUN_P10B_TESTS" not in job["env"]
    assert "DATAPILOT_P16_REHEARSAL" not in job["env"]
    service = job["services"]["postgres"]
    assert service["env"]["POSTGRES_DB"] == "datapilot_test_ci"
    assert ":0.8.6-pg17@sha256:" in service["image"]


def test_failure_is_not_masked_by_tee_or_continue_on_error(workflow):
    for step in workflow["jobs"]["checks"]["steps"]:
        assert "continue-on-error" not in step
        if "run" in step:
            assert step["shell"] == "bash"
            assert "set -euo pipefail" in step["run"]
            assert "|| true" not in step["run"]


def test_failed_unit_step_does_not_hide_pg_or_static_evidence(workflow):
    steps = workflow["jobs"]["checks"]["steps"]
    pg = next(s for s in steps if "integration.xml" in s.get("run", ""))
    assert "!cancelled()" in pg["if"] and "steps.initialize.outcome" in pg["if"]
    marker = "integration and not live and not p10a and not p10b and not p16"
    assert f'-m "{marker}"' in pg["run"]
    assert "--cov-append" in pg["run"]
    unit = next(s for s in steps if "unit.xml" in s.get("run", ""))
    assert "not integration and not live" in unit["run"]
    assert any("scripts/collect_test_scope.py" in s.get("run", "") for s in steps)
    for step in steps:
        if "ruff " in step.get("run", ""):
            assert "!cancelled()" in step["if"]


def test_upload_preserves_each_attempt_without_private_test_artifacts(workflow):
    upload = workflow["jobs"]["checks"]["steps"][-1]
    assert upload["if"] == "${{ always() }}"
    assert upload["uses"].startswith("actions/upload-artifact@")
    options = upload["with"]
    assert options["path"] == "artifacts/ci/"
    assert options["include-hidden-files"] == "false"
    assert options["if-no-files-found"] == "error"
    assert "matrix.python" in options["name"] and "github.run_attempt" in options["name"]
    assert options.get("overwrite", "false") == "false"


def test_scope_collector_counts_marker_overlap_without_executing_tests(tmp_path):
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n integration: local control\n live: collection only\n"
        " p10a: tenant rehearsal\n p10b: operations rehearsal\n p16: dedicated rehearsal\n",
        encoding="utf-8",
    )
    (tmp_path / "test_public_scope.py").write_text(
        "import pytest\n"
        "def test_unit(): raise AssertionError('must only collect')\n"
        "@pytest.mark.integration\n"
        "def test_pg(): raise AssertionError('must only collect')\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.live\n"
        "def test_pg_live(): raise AssertionError('must only collect')\n"
        "@pytest.mark.live\n"
        "def test_live_only(): raise AssertionError('must only collect')\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.p10a\n"
        "def test_tenant(): raise AssertionError('must only collect')\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.p10b\n"
        "def test_operations(): raise AssertionError('must only collect')\n"
        "@pytest.mark.integration\n"
        "@pytest.mark.p16\n"
        "def test_p16(): raise AssertionError('must only collect')\n",
        encoding="utf-8",
    )
    output = tmp_path / "scope.json"
    script = Path(__file__).resolve().parents[1] / "scripts/collect_test_scope.py"
    result = subprocess.run(
        [sys.executable, str(script), str(output)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    scope = json.loads(output.read_text(encoding="utf-8"))
    assert scope["scope"] == "standard-ci" and scope["full_ci"] is False
    assert scope["planned_tests"] == 7
    assert scope["planned_ci_tests"] == 2
    assert scope["planned_pg_tests"] == 1
    assert scope["planned_nonintegration_tests"] == 1
    assert scope["planned_p10a_tests"] == 1
    assert scope["planned_p10b_tests"] == 1
    assert scope["planned_p16_tests"] == 1
    assert scope["planned_live_tests"] == 2
    assert scope["planned_live_only_tests"] == 1
    assert scope["ci_result"] == "NOT_RUN"


@pytest.mark.parametrize("phase", ["P10A", "P10B"])
def test_rehearsal_requires_dedicated_opt_in_and_profile(monkeypatch, phase):
    flag = f"DATAPILOT_RUN_{phase}_TESTS"
    profile = f"DATAPILOT_{phase}_CELLS"
    monkeypatch.setenv("DATAPILOT_RUN_DB_TESTS", "1")
    monkeypatch.setenv("DATAPILOT_TEST_ISOLATED", "1")
    monkeypatch.setenv("DATAPILOT_RUN_LIVE_TESTS", "0")
    monkeypatch.delenv(flag, raising=False)
    monkeypatch.delenv(profile, raising=False)
    with pytest.raises(pytest.skip.Exception, match=flag):
        rehearsal_profiles(phase)
    monkeypatch.setenv(flag, "1")
    with pytest.raises(pytest.fail.Exception, match=profile):
        rehearsal_profiles(phase)
    monkeypatch.setenv(profile, "{invalid")
    with pytest.raises(pytest.fail.Exception, match="invalid synthetic cell profile"):
        rehearsal_profiles(phase)
    monkeypatch.setenv("DATAPILOT_RUN_LIVE_TESTS", "1")
    with pytest.raises(pytest.fail.Exception, match="disabled Live"):
        rehearsal_profiles(phase)
