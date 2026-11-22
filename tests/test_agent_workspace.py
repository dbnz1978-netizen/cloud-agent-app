from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.agent_workspace import (
    agent_script_path,
    build_agent_runner_code,
    ensure_agent_workspace,
)


def test_agent_workspace_creates_local_template_without_overwriting_code(tmp_path: Path):
    folder = ensure_agent_workspace("deepseek", root=tmp_path)
    script = folder / "agent.py"
    assert script.is_file()
    assert "def run(context: dict)" in script.read_text(encoding="utf-8")
    script.write_text("def run(context): return {'ok': True}\n", encoding="utf-8")
    ensure_agent_workspace("deepseek", root=tmp_path)
    assert script.read_text(encoding="utf-8") == "def run(context): return {'ok': True}\n"


def test_agent_runner_loads_only_the_preinstalled_local_module_and_passes_scoped_secrets(tmp_path: Path, capsys):
    folder = ensure_agent_workspace("deepseek", root=tmp_path)
    script = agent_script_path("deepseek", root=tmp_path)
    script.write_text(
        "def run(context):\n"
        "    return {\n"
        "        'agent_id': context['agent_id'],\n"
        "        'query': context['parameters']['query'],\n"
        "        'secret_present': context['secrets']['DEEPSEEK_API_KEY'] == 'local-test-secret',\n"
        "        'job_id': context['job_id'],\n"
        "    }\n",
        encoding="utf-8",
    )
    code = build_agent_runner_code(
        "deepseek",
        {"query": "hello"},
        {"DEEPSEEK_API_KEY": "local-test-secret"},
        job_id="job123",
        input_dir=str(tmp_path / "input"),
        output_dir=str(tmp_path / "output"),
        stream={"id": "main", "repository": "owner/queue"},
        root=tmp_path,
    )
    assert script.name in code
    assert "DEEPSEEK_API_KEY" in code
    assert "python_code" not in code
    exec(compile(code, "agent-runner.py", "exec"), {})
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "agent_result": {
            "agent_id": "deepseek",
            "query": "hello",
            "secret_present": True,
            "job_id": "job123",
        }
    }
    assert folder.is_dir()


def test_agent_runner_rejects_symlinked_local_script(tmp_path: Path):
    import os
    folder = ensure_agent_workspace("deepseek", root=tmp_path)
    target = tmp_path / "outside.py"
    target.write_text("def run(context): return {}", encoding="utf-8")
    script = folder / "agent.py"
    script.unlink()
    try:
        script.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic-link creation is not permitted on this Windows runner.")
    with pytest.raises(FileNotFoundError):
        build_agent_runner_code(
            "deepseek", {}, {}, job_id="job123",
            input_dir=str(tmp_path), output_dir=str(tmp_path), root=tmp_path,
        )


def test_agent_workspace_rejects_invalid_ids(tmp_path: Path):
    for value in ("../escape", "A B", "", "x/y"):
        with pytest.raises(ValueError):
            ensure_agent_workspace(value, root=tmp_path)
