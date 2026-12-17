import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.audit import (
    ValidationOutcome,
    ValidatorRegistry,
    deterministic_pre_fix,
)
from core.pipeline import AutonomousPipeline, run_local_hard_gate


def test_python_validation_in_process_no_subprocess_or_pyc(tmp_path: Path, monkeypatch):
    def _forbid_subprocess(*args, **kwargs):
        raise AssertionError("subprocess.run must NOT be called for .py validation")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    good_py = tmp_path / "good.py"
    good_py.write_text("def ok(x):\n    return x + 1\n", encoding="utf-8")
    bad_py = tmp_path / "bad.py"
    bad_py.write_text("def broken(x):\n    return x +\n", encoding="utf-8")

    errs = run_local_hard_gate(tmp_path, ["good.py", "bad.py"])
    assert len(errs) == 1
    assert "bad.py" in errs[0]
    assert "line 2" in errs[0]
    assert not (tmp_path / "__pycache__").exists()


def test_validator_registry_polyglot_outcomes_and_cache(tmp_path: Path, monkeypatch):
    reg = ValidatorRegistry()

    # 1. JSON PASS & FAIL
    r_json_ok = reg.validate("cfg.json", '{"a": 1}', workspace=tmp_path)
    assert r_json_ok.outcome == ValidationOutcome.PASS
    r_json_cached = reg.validate("cfg.json", '{"a": 1}', workspace=tmp_path)
    assert r_json_cached.cached is True

    r_json_fail = reg.validate("bad.json", '{"a": 1, "b": }', workspace=tmp_path)
    assert r_json_fail.outcome == ValidationOutcome.FAIL
    assert r_json_fail.line == 1

    # 2. HTML: missing local asset -> FAIL; valid importmap + local file -> PASS; unclosed <script> -> TRUNCATED
    (tmp_path / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
    r_html_missing = reg.validate("index.html", '<script src="./missing.js"></script>', workspace=tmp_path)
    assert r_html_missing.outcome == ValidationOutcome.FAIL

    r_html_ok = reg.validate(
        "index.html",
        '<script type="importmap">{"imports":{"app":"./app.js"}}</script><script src="./app.js"></script>',
        workspace=tmp_path,
    )
    assert r_html_ok.outcome == ValidationOutcome.PASS

    r_html_trunc = reg.validate("trunc.html", "<html><body><script>const a = 1;", workspace=tmp_path)
    assert r_html_trunc.outcome == ValidationOutcome.TRUNCATED

    # 3. JS missing relative import -> FAIL; missing node -> UNVERIFIED(unavailable); timeout -> UNVERIFIED(timeout)
    monkeypatch.setattr("shutil.which", lambda name: None)
    r_js_unavail = reg.validate("mod.js", "export const y = 2;\n", workspace=tmp_path)
    assert r_js_unavail.outcome == ValidationOutcome.UNVERIFIED
    assert r_js_unavail.reason == "unavailable"

    monkeypatch.setattr("shutil.which", lambda name: "node" if name == "node" else None)
    (tmp_path / "imp.js").write_text("import { z } from './nope.js';\n", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
    )
    r_js_missing_imp = reg.validate("imp.js", "import { z } from './nope.js';\n", workspace=tmp_path)
    assert r_js_missing_imp.outcome == ValidationOutcome.FAIL
    assert r_js_missing_imp.rule == "local_import"

    (tmp_path / "slow.js").write_text("const ok = 1;\n", encoding="utf-8")

    def _timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="node", timeout=10)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    r_js_to = reg.validate("slow.js", "const ok = 1;\n", workspace=tmp_path)
    assert r_js_to.outcome == ValidationOutcome.UNVERIFIED
    assert r_js_to.reason == "timeout"

    # 4. Unsupported extension -> SKIPPED
    r_skip = reg.validate("notes.txt", "hello world", workspace=tmp_path)
    assert r_skip.outcome == ValidationOutcome.SKIPPED


def test_deterministic_pre_fixer_and_truncation_detection(tmp_path: Path):
    raw = "\ufeff```python:mod.py\r\ndef f():\r\n    return 42\r\n```\r\n"
    fixed = deterministic_pre_fix(raw, "mod.py")
    assert fixed == "def f():\n    return 42"

    reg = ValidatorRegistry()
    r_trunc = reg.validate("cut.py", "def f(x):\n    return (x + 1", workspace=tmp_path)
    assert r_trunc.outcome == ValidationOutcome.TRUNCATED


@pytest.mark.asyncio
async def test_pipeline_staging_anti_rework_and_unverified_never_triggers_contract_recovery(tmp_path: Path, monkeypatch):
    # 1. Staging keeps existing workspace file intact on FAIL and stops on unchanged sha256
    target_path = tmp_path / "calc.py"
    target_path.write_text("def stable():\n    return 1\n", encoding="utf-8")

    calls = []

    class _RepeatFailOrch:
        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            calls.append(req_id)
            return "```python:calc.py\ndef broken(:\n    pass\n```"

    pipe = AutonomousPipeline(_RepeatFailOrch())
    await pipe._refresh_available_models()
    _, _, errs = await pipe._run_module_file(
        role="core",
        target_file="calc.py",
        instructions="broken",
        compressed_spec="broken",
        workspace=tmp_path,
        req_id="anti",
    )
    assert errs
    # Anti-rework stops after max_repair_attempts_per_file=2 without escalating across all 4 tiers (would be 8+ calls)
    assert len(calls) <= 3
    # Original workspace file must NOT be overwritten by failed staging candidate
    assert "def stable():" in target_path.read_text(encoding="utf-8")

    # 2. UNVERIFIED never triggers contract_recovery and passes cleanly
    monkeypatch.setattr("shutil.which", lambda name: None)
    unv_calls = []

    class _UnverifiedJsOrch:
        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            unv_calls.append(req_id)
            return "```javascript:widget.js\nexport const w = 1;\n```"

    pipe2 = AutonomousPipeline(_UnverifiedJsOrch())
    await pipe2._refresh_available_models()
    _, written, errs2 = await pipe2._run_module_file(
        role="ui",
        target_file="widget.js",
        instructions="widget",
        compressed_spec="widget",
        workspace=tmp_path,
        req_id="unv",
    )
    assert errs2 == []
    assert written == ["widget.js"]
    assert len(unv_calls) == 1
