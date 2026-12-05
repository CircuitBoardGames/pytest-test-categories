"""The CI gate runs the bytecode-reading tests on every Python version the package supports.

The external-systems detector (adapters/external_systems.py) reads CPython bytecode, whose
opcodes differ between releases, so passing on the runner's one python3 says nothing about
the others (#37). The network blocker patches private standard-library names (asyncio's
datagram transport classes, ssl.SSLSocket._real_connect) that may change between releases too,
so its tests run on every version as well (#51).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.forgejo' / 'workflows' / 'test.yml'
BYTECODE_TESTS = ('tests/test_external_systems_module.py', 'tests/test_external_systems_feature.py')
# The network blocker patches private names that differ between releases: asyncio's datagram
# transport classes and ssl.SSLSocket._real_connect (#51).
PRIVATE_NAME_TESTS = ('tests/test_network_blocker_module.py', 'tests/integration/it_network_blocker_integration.py')


def _supported_versions() -> set[str]:
    classifiers = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['classifiers']
    pattern = re.compile(r'^Programming Language :: Python :: (3\.\d+)$')
    return {match.group(1) for classifier in classifiers if (match := pattern.match(classifier))}


def _jobs_running_on_each_version() -> dict[str, list[str]]:
    """Map each Python version a matrix job runs on to the commands that job runs."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    commands: dict[str, list[str]] = {}
    for job in workflow['jobs'].values():
        versions = job.get('strategy', {}).get('matrix', {}).get('python', [])
        runs = [step['run'] for step in job['steps'] if 'run' in step]
        for version in versions:
            commands.setdefault(str(version), []).extend(runs)
    return commands


@pytest.mark.medium
class DescribeCiPythonVersions:
    def it_runs_the_bytecode_tests_on_every_supported_python(self) -> None:
        """Each classifier version has a CI job that installs it and runs the external-systems tests."""
        supported = _supported_versions()
        jobs = _jobs_running_on_each_version()

        assert supported == {'3.11', '3.12', '3.13', '3.14'}
        assert supported <= set(jobs)
        for version in sorted(supported):
            script = '\n'.join(jobs[version])
            assert '--python ${{ matrix.python }}' in script
            assert all(test_file in script for test_file in BYTECODE_TESTS)
            assert all(test_file in script for test_file in PRIVATE_NAME_TESTS)
            assert 'assert v == "${{ matrix.python }}"' in script  # the job checks which interpreter it was given
            assert '||' not in script
        for job in yaml.safe_load(WORKFLOW.read_text())['jobs'].values():
            if 'matrix' in job.get('strategy', {}):
                assert not any('continue-on-error' in part for part in (job, *job['steps']))
