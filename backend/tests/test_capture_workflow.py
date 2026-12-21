"""Offline guards for the additional research capture workflow."""

import re
from pathlib import Path


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
CAPTURE = (WORKFLOWS / "capture-research.yml").read_text()
INGEST = (WORKFLOWS / "ingest.yml").read_text()


def step(workflow: str, name: str) -> str:
    marker = f"      - name: {name}\n"
    assert workflow.count(marker) == 1
    return workflow.split(marker)[1].split("      - name: ", 1)[0].rstrip()


def test_capture_workflow_is_manual_only():
    triggers = CAPTURE.split("\non:\n")[1].split("\npermissions:")[0]
    assert re.findall(r"^  (\S.*)$", triggers, re.MULTILINE) == ["workflow_dispatch:"], (
        "standalone capture must be manual-only to protect ingestion"
    )


def test_capture_dispatch_self_test_defaults_off():
    triggers = CAPTURE.split("\non:\n")[1].split("\npermissions:")[0]
    assert "    inputs:\n      research_capture_self_test:\n" in triggers
    assert "        type: boolean\n        required: true\n        default: false\n" in triggers, (
        "self-test must default to off"
    )


def test_capture_has_independent_concurrency():
    group = "  group: fpl-research-capture\n"
    assert "concurrency:\n" + group in CAPTURE and group not in INGEST, "independent group required"
    assert group + "  cancel-in-progress: false\n" in CAPTURE, "capture must not cancel an active run"


def test_capture_reuses_restricted_setup():
    assert "\npermissions:\n  contents: read\n\n" in CAPTURE, "read-only checkout required"
    assert CAPTURE.count("permissions:") == 1
    assert "    timeout-minutes: 12\n" in CAPTURE
    assert "        working-directory: backend\n" in CAPTURE
    # Keep the pinned actions, frozen install and private CA handling in sync.
    setup = CAPTURE.split("    steps:\n")[1].split("      - name: Capture research bundle")[0]
    expected = INGEST.split("    steps:\n")[1].split("      - name: Ingest shared data")[0]
    assert setup == expected, "capture must reuse the restricted ingestion setup"
    assert CAPTURE.count("uses:") == setup.count("uses:")
    assert "          persist-credentials: false\n" in setup
    assert "          umask 077\n" in setup


def test_capture_only_uses_existing_commands_and_secrets():
    assert "fpl_optimizer.ingest" not in CAPTURE
    assert "secrets." not in CAPTURE.split("    steps:\n")[0]
    command = ".venv/bin/python -m fpl_optimizer.capture_research"
    assert re.findall(r"^ +run: (.+)$", CAPTURE, re.MULTILINE) == [
        "|", "|", command, command + " --self-test",
    ], "expected setup, capture and optional self-test only"
    for name in ("Capture research bundle", "Self-test research storage"):
        body = step(CAPTURE, name)
        assert "        timeout-minutes: 4\n" in body, f"missing step limit for {name}"
        options, marker, bindings = body.partition("        env:\n")
        assert marker and "secrets." not in options
        assert bindings == step(INGEST, name).partition(marker)[2], f"{name} must match ingestion"


def test_storage_self_test_requires_manual_opt_in():
    guard = (
        "        if: ${{ github.event_name == 'workflow_dispatch' "
        "&& inputs.research_capture_self_test == true }}\n"
    )
    assert step(CAPTURE, "Self-test research storage").startswith(guard), "missing manual self-test guard"
    assert CAPTURE.count("--self-test") == 1
    assert "if:" not in step(CAPTURE, "Capture research bundle")
