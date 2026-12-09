"""No PR-controlled step output is pasted into a run: script of this repo's test.yml.

The runner substitutes ${{ }} into a run: script's TEXT before bash parses it, so tests_dir (from the PR's
.ci-scope.json) and CI-Scope's targets (the PR's test-file names) ran as shell when they held ';', '$( )' or
a newline. They reach the shell through env: instead. The python-versions job's ${{ matrix.python }} stays:
its values are this file's own literals, not text from the PR.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.forgejo' / 'workflows' / 'test.yml'
EXPRESSION = re.compile(r'\$\{\{(.*?)\}\}', re.DOTALL)


def _steps() -> list[dict[str, Any]]:
    return [step for job in yaml.safe_load(WORKFLOW.read_text())['jobs'].values() for step in job.get('steps', [])]


def _run_cfg(tmp_path: Path, value: str) -> tuple[subprocess.CompletedProcess[str], str]:
    (script,) = [step['run'] for step in _steps() if step.get('id') == 'cfg']
    (tmp_path / '.ci-scope.json').write_text(json.dumps({'tests_dir': value}))
    out = tmp_path / 'out'
    out.write_text('')
    result = subprocess.run(  # noqa: S603 - the script is this repo's own workflow step
        ['bash', '-e', '-c', script],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, 'GITHUB_OUTPUT': str(out)},
        check=False,
    )
    assert not (tmp_path / 'PWNED').exists()
    return result, out.read_text()


@pytest.mark.medium
class DescribeCiWorkflowTakesNoPrText:
    def it_pastes_no_expression_but_a_matrix_value_into_a_run_script(self) -> None:
        runs = [step['run'] for step in _steps() if 'run' in step]
        pasted = [expr.strip() for run in runs for expr in EXPRESSION.findall(run)]

        assert len(runs) > 5
        assert [expr for expr in pasted if not expr.startswith('matrix.')] == []

    def it_never_globs_the_targets_split(self) -> None:
        (step,) = [step for step in _steps() if step.get('name') == 'pytest']
        lines = [line.strip() for line in step['run'].splitlines()]

        assert lines.index('set -f') < next(i for i, line in enumerate(lines) if '$TARGETS' in line)

    @pytest.mark.parametrize(
        'value', ['tests; touch PWNED #', '$(touch PWNED)', 'tests\ntargets=x', 'tests/../../outside']
    )
    def it_refuses_anything_but_a_plain_path_in_the_cfg_step(self, tmp_path: Path, value: str) -> None:
        result, out = _run_cfg(tmp_path, value)

        assert result.returncode != 0
        assert out == ''

    @pytest.mark.parametrize('value', ['tests', 'tests/deploy'])
    def it_writes_a_plain_path_in_the_cfg_step__control(self, tmp_path: Path, value: str) -> None:
        """PASSES ON BASE: the old step wrote a plain path too; this pins that the fix still does."""
        result, out = _run_cfg(tmp_path, value)

        assert result.returncode == 0, result.stderr
        assert out == f'tests_dir={value}\n'
