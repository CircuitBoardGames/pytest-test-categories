"""Test the process blocker adapters.

This module tests both the FakeProcessBlocker (test adapter) and
SubprocessPatchingBlocker (production adapter) implementations.

The process blockers follow hexagonal architecture:
- ProcessBlockerPort is the Port (interface)
- FakeProcessBlocker is a Test Adapter (test double)
- SubprocessPatchingBlocker is a Production Adapter (real implementation)

This follows the same pattern as the network and filesystem blocker modules.

Note: S108 warnings about /tmp paths are suppressed because these are symbolic
test values for testing argument handling, not actual insecure temp file usage.
"""
# ruff: noqa: S108

from __future__ import annotations

import concurrent.futures.process
import multiprocessing
import os
import subprocess
import threading
from typing import TYPE_CHECKING

import pytest
from icontract import ViolationError

from pytest_test_categories.adapters.fake_process import FakeProcessBlocker
from pytest_test_categories.adapters.process import SubprocessPatchingBlocker
from pytest_test_categories.adapters.threading import ThreadPatchingMonitor
from pytest_test_categories.exceptions import SubprocessViolationError
from pytest_test_categories.ports.network import (
    BlockerState,
    EnforcementMode,
)
from pytest_test_categories.ports.process import SpawnAttempt
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.small
class DescribeFakeProcessBlocker:
    """Tests for the FakeProcessBlocker test double."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the blocker initializes in INACTIVE state."""
        blocker = FakeProcessBlocker()

        assert blocker.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        blocker = FakeProcessBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.state == BlockerState.ACTIVE

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.deactivate()

        assert blocker.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(ViolationError, match='INACTIVE'):
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        blocker = FakeProcessBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.deactivate()

    def it_records_activation_parameters(self) -> None:
        """Verify the blocker records test size and enforcement mode."""
        blocker = FakeProcessBlocker()

        blocker.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert blocker.current_test_size == TestSize.MEDIUM
        assert blocker.current_enforcement_mode == EnforcementMode.WARN

    def it_blocks_all_spawns_for_small_tests(self) -> None:
        """Verify small tests cannot spawn any processes."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is False
        assert blocker.check_spawn_allowed('ls', ('-la',)) is False
        assert blocker.check_spawn_allowed('echo', ('hello',)) is False

    def it_allows_all_spawns_for_medium_tests(self) -> None:
        """Verify medium tests can spawn processes."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is True
        assert blocker.check_spawn_allowed('pytest', ('tests/',)) is True

    def it_allows_all_spawns_for_large_tests(self) -> None:
        """Verify large tests can spawn processes."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is True
        assert blocker.check_spawn_allowed('docker', ('run', 'image')) is True

    def it_allows_all_spawns_for_xlarge_tests(self) -> None:
        """Verify xlarge tests can spawn processes."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.XLARGE, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is True
        assert blocker.check_spawn_allowed('kubectl', ('apply', '-f', 'manifest.yaml')) is True

    def it_records_spawn_attempts(self) -> None:
        """Verify the blocker tracks process spawn attempts."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.check_spawn_allowed('python', ('script.py',))
        blocker.check_spawn_allowed('ls', ('-la', '/tmp'))

        assert len(blocker.spawn_attempts) == 2
        assert blocker.spawn_attempts[0] == SpawnAttempt(
            command='python',
            args=('script.py',),
            test_nodeid='',
            allowed=False,
            method='check_spawn_allowed',
        )
        assert blocker.spawn_attempts[1] == SpawnAttempt(
            command='ls',
            args=('-la', '/tmp'),
            test_nodeid='',
            allowed=False,
            method='check_spawn_allowed',
        )

    def it_raises_on_violation_in_strict_mode(self) -> None:
        """Verify on_violation raises SubprocessViolationError in STRICT mode."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(SubprocessViolationError) as exc_info:
            blocker.on_violation('python', ('script.py',), 'test_module.py::test_fn', 'subprocess.run')

        assert exc_info.value.command == 'python'
        assert exc_info.value.command_args == ('script.py',)
        assert exc_info.value.method == 'subprocess.run'
        assert exc_info.value.test_size == TestSize.SMALL

    def it_records_warning_in_warn_mode(self) -> None:
        """Verify on_violation records warning in WARN mode."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)

        blocker.on_violation('python', ('script.py',), 'test_module.py::test_fn', 'subprocess.run')

        assert len(blocker.warnings) == 1
        assert 'python' in blocker.warnings[0]
        assert 'subprocess.run' in blocker.warnings[0]

    def it_does_nothing_in_off_mode(self) -> None:
        """Verify on_violation does nothing in OFF mode."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.OFF)

        blocker.on_violation('python', ('script.py',), 'test_module.py::test_fn', 'subprocess.run')

        assert len(blocker.warnings) == 0

    def it_fails_check_spawn_when_inactive(self) -> None:
        """Verify check_spawn_allowed raises when INACTIVE."""
        blocker = FakeProcessBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.check_spawn_allowed('python', ('script.py',))

    def it_fails_on_violation_when_inactive(self) -> None:
        """Verify on_violation raises when INACTIVE."""
        blocker = FakeProcessBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.on_violation('python', ('script.py',), 'test::fn', 'subprocess.run')

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns blocker to initial state."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.check_spawn_allowed('python', ('script.py',))

        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE
        assert blocker.current_test_size is None
        assert blocker.current_enforcement_mode is None
        assert len(blocker.spawn_attempts) == 0
        assert len(blocker.warnings) == 0

    def it_resets_even_when_active(self) -> None:
        """Verify reset() works regardless of current state."""
        blocker = FakeProcessBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE

    def it_tracks_call_counts(self) -> None:
        """Verify the blocker tracks method invocation counts."""
        blocker = FakeProcessBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.check_spawn_allowed('cmd1', ())
        blocker.check_spawn_allowed('cmd2', ())
        blocker.deactivate()

        assert blocker.activate_count == 1
        assert blocker.deactivate_count == 1
        assert blocker.check_count == 2


@pytest.mark.small
class DescribeSubprocessPatchingBlocker:
    """Tests for the SubprocessPatchingBlocker production adapter."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the blocker initializes in INACTIVE state."""
        blocker = SubprocessPatchingBlocker()

        assert blocker.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.state == BlockerState.ACTIVE

        blocker.deactivate()

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.deactivate()

        assert blocker.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(ViolationError, match='INACTIVE'):
                blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        finally:
            blocker.reset()

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        blocker = SubprocessPatchingBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.deactivate()

    def it_stores_activation_parameters(self) -> None:
        """Verify the blocker stores test size and enforcement mode."""
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert blocker.current_test_size == TestSize.MEDIUM
        assert blocker.current_enforcement_mode == EnforcementMode.WARN

        blocker.deactivate()

    def it_blocks_all_spawns_for_small_tests(self) -> None:
        """Verify small tests cannot spawn any processes."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is False
        assert blocker.check_spawn_allowed('ls', ('-la',)) is False

        blocker.deactivate()

    def it_allows_all_spawns_for_medium_tests(self) -> None:
        """Verify medium tests can spawn processes."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is True
        assert blocker.check_spawn_allowed('pytest', ('tests/',)) is True

        blocker.deactivate()

    def it_allows_all_spawns_for_large_tests(self) -> None:
        """Verify large tests can spawn processes."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

        assert blocker.check_spawn_allowed('python', ('script.py',)) is True

        blocker.deactivate()

    def it_raises_on_violation_in_strict_mode(self) -> None:
        """Verify on_violation raises SubprocessViolationError in STRICT mode."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(SubprocessViolationError) as exc_info:
            blocker.on_violation('python', ('script.py',), 'test_module.py::test_fn', 'subprocess.run')

        assert exc_info.value.command == 'python'
        assert exc_info.value.command_args == ('script.py',)

        blocker.deactivate()

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns blocker to initial state."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE
        assert blocker.current_test_size is None
        assert blocker.current_enforcement_mode is None

    def it_patches_subprocess_popen_on_activate(self) -> None:
        """Verify subprocess.Popen is patched when activated."""
        original_popen = subprocess.Popen
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert subprocess.Popen is not original_popen

        blocker.deactivate()

        assert subprocess.Popen is original_popen

    def it_patches_subprocess_run_on_activate(self) -> None:
        """Verify subprocess.run is patched when activated."""
        original_run = subprocess.run
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert subprocess.run is not original_run

        blocker.deactivate()

        assert subprocess.run is original_run

    def it_patches_subprocess_call_on_activate(self) -> None:
        """Verify subprocess.call is patched when activated."""
        original_call = subprocess.call
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert subprocess.call is not original_call

        blocker.deactivate()

        assert subprocess.call is original_call

    def it_patches_subprocess_check_call_on_activate(self) -> None:
        """Verify subprocess.check_call is patched when activated."""
        original_check_call = subprocess.check_call
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert subprocess.check_call is not original_check_call

        blocker.deactivate()

        assert subprocess.check_call is original_check_call

    def it_patches_subprocess_check_output_on_activate(self) -> None:
        """Verify subprocess.check_output is patched when activated."""
        original_check_output = subprocess.check_output
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert subprocess.check_output is not original_check_output

        blocker.deactivate()

        assert subprocess.check_output is original_check_output

    def it_patches_os_system_on_activate(self) -> None:
        """Verify os.system is patched when activated."""
        original_os_system = os.system
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert os.system is not original_os_system

        blocker.deactivate()

        assert os.system is original_os_system

    def it_patches_os_popen_on_activate(self) -> None:
        """Verify os.popen is patched when activated."""
        original_os_popen = os.popen
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert os.popen is not original_os_popen

        blocker.deactivate()

        assert os.popen is original_os_popen

    def it_patches_multiprocessing_process_on_activate(self) -> None:
        """Verify multiprocessing.Process is patched when activated."""
        original_mp_process = multiprocessing.Process
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert multiprocessing.Process is not original_mp_process

        blocker.deactivate()

        assert multiprocessing.Process is original_mp_process

    def it_pickles_a_patched_process_as_a_class_pickle_can_find(self) -> None:
        """Verify a patched Process reduces to a class reachable by import path.

        forkserver (Python 3.14's Linux default) pickles the Process it starts, and pickle finds a
        class by import path. The patched class is local to a method, so `start()` raised
        PicklingError before any process existed. The child only runs the target, so it is rebuilt
        as the unpatched Process -- including under a blocker that is itself nested in another.
        """
        import pickle  # noqa: PLC0415

        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)
        try:
            proc = multiprocessing.Process(target=print)
            rebuilt_as = proc.__reduce_ex__(pickle.DEFAULT_PROTOCOL)[1][0]
            assert rebuilt_as.__qualname__ == 'Process'
            assert pickle.loads(pickle.dumps(rebuilt_as)) is rebuilt_as  # noqa: S301
        finally:
            blocker.deactivate()

    def it_restores_all_functions_on_reset(self) -> None:
        """Verify all patched functions are restored on reset."""
        original_popen = subprocess.Popen
        original_run = subprocess.run
        original_os_system = os.system
        blocker = SubprocessPatchingBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.reset()

        assert subprocess.Popen is original_popen
        assert subprocess.run is original_run
        assert os.system is original_os_system


@pytest.mark.small
class DescribeSubprocessViolationError:
    """Tests for the SubprocessViolationError exception."""

    def it_stores_command_and_args(self) -> None:
        """Verify the exception stores command and args."""
        error = SubprocessViolationError(
            test_size=TestSize.SMALL,
            test_nodeid='test_module.py::test_fn',
            command='python',
            command_args=('script.py', '--verbose'),
            method='subprocess.run',
        )

        assert error.command == 'python'
        assert error.command_args == ('script.py', '--verbose')
        assert error.method == 'subprocess.run'

    def it_stores_test_context(self) -> None:
        """Verify the exception stores test size and nodeid."""
        error = SubprocessViolationError(
            test_size=TestSize.SMALL,
            test_nodeid='tests/test_cli.py::test_run',
            command='bash',
            command_args=('-c', 'echo hello'),
            method='os.system',
        )

        assert error.test_size == TestSize.SMALL
        assert error.test_nodeid == 'tests/test_cli.py::test_run'

    def it_includes_command_in_message(self) -> None:
        """Verify the error message includes the command."""
        error = SubprocessViolationError(
            test_size=TestSize.SMALL,
            test_nodeid='test_module.py::test_fn',
            command='python',
            command_args=('script.py',),
            method='subprocess.run',
        )

        assert 'python' in str(error)
        assert 'subprocess.run' in str(error)

    def it_includes_remediation_for_small_tests(self) -> None:
        """Verify remediation suggestions are included for small tests."""
        error = SubprocessViolationError(
            test_size=TestSize.SMALL,
            test_nodeid='test_module.py::test_fn',
            command='python',
            command_args=('script.py',),
            method='subprocess.run',
        )

        message = str(error)
        assert 'Mock' in message or 'mock' in message
        assert 'medium' in message.lower()

    def it_handles_empty_args(self) -> None:
        """Verify the exception handles empty args gracefully."""
        error = SubprocessViolationError(
            test_size=TestSize.SMALL,
            test_nodeid='test_module.py::test_fn',
            command='ls',
            command_args=(),
            method='subprocess.run',
        )

        assert 'no args' in str(error).lower()


@pytest.mark.small
class DescribeSpawnAttempt:
    """Tests for the SpawnAttempt model."""

    def it_is_immutable(self) -> None:
        """Verify SpawnAttempt is frozen/immutable."""
        attempt = SpawnAttempt(
            command='python',
            args=('script.py',),
            test_nodeid='test::fn',
            allowed=False,
            method='subprocess.run',
        )

        with pytest.raises(Exception):  # noqa: B017, PT011
            attempt.command = 'other'  # type: ignore[misc]

    def it_stores_all_fields(self) -> None:
        """Verify all fields are stored correctly."""
        attempt = SpawnAttempt(
            command='python',
            args=('script.py', '--verbose'),
            test_nodeid='tests/test_cli.py::test_run',
            allowed=True,
            method='subprocess.Popen',
        )

        assert attempt.command == 'python'
        assert attempt.args == ('script.py', '--verbose')
        assert attempt.test_nodeid == 'tests/test_cli.py::test_run'
        assert attempt.allowed is True
        assert attempt.method == 'subprocess.Popen'

    def it_supports_equality(self) -> None:
        """Verify SpawnAttempt supports equality comparison."""
        attempt1 = SpawnAttempt(
            command='python',
            args=('script.py',),
            test_nodeid='test::fn',
            allowed=False,
            method='subprocess.run',
        )
        attempt2 = SpawnAttempt(
            command='python',
            args=('script.py',),
            test_nodeid='test::fn',
            allowed=False,
            method='subprocess.run',
        )

        assert attempt1 == attempt2


@pytest.mark.small
class DescribeExtractCommandAndArgs:
    """Tests for the _extract_command_and_args method."""

    def it_extracts_command_from_list(self) -> None:
        """Verify list input extracts command and args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args(['python', 'script.py', '--verbose'])

        assert command == 'python'
        assert args == ('script.py', '--verbose')

    def it_extracts_command_from_string(self) -> None:
        """Verify string input returns command with empty args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args('python script.py')

        assert command == 'python script.py'
        assert args == ()

    def it_handles_empty_list(self) -> None:
        """Verify empty list returns stringified input with empty args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args([])

        assert command == '[]'
        assert args == ()

    def it_handles_none_input(self) -> None:
        """Verify None input returns stringified None with empty args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args(None)

        assert command == 'None'
        assert args == ()

    def it_handles_single_item_list(self) -> None:
        """Verify single item list extracts command with no args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args(['python'])

        assert command == 'python'
        assert args == ()

    def it_handles_tuple_input(self) -> None:
        """Verify tuple input extracts command and args."""
        blocker = SubprocessPatchingBlocker()

        command, args = blocker._extract_command_and_args(('echo', 'hello', 'world'))

        assert command == 'echo'
        assert args == ('hello', 'world')


@pytest.mark.small
class DescribeSubprocessPatchingBlockerBlocking:
    """Tests that verify subprocess calls are blocked for small tests."""

    def it_blocks_subprocess_popen_for_small_tests(self) -> None:
        """Verify patched subprocess.Popen raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                subprocess.Popen(['echo', 'test'])  # noqa: S607

            assert exc_info.value.method == 'subprocess.Popen'
            assert exc_info.value.command == 'echo'
        finally:
            blocker.deactivate()

    def it_blocks_subprocess_run_for_small_tests(self) -> None:
        """Verify patched subprocess.run raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                subprocess.run(['echo', 'test'], check=False)  # noqa: S607

            assert exc_info.value.method == 'subprocess.run'
            assert exc_info.value.command == 'echo'
        finally:
            blocker.deactivate()

    def it_blocks_subprocess_call_for_small_tests(self) -> None:
        """Verify patched subprocess.call raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                subprocess.call(['echo', 'test'])  # noqa: S607

            assert exc_info.value.method == 'subprocess.call'
        finally:
            blocker.deactivate()

    def it_blocks_subprocess_check_call_for_small_tests(self) -> None:
        """Verify patched subprocess.check_call raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                subprocess.check_call(['echo', 'test'])  # noqa: S607

            assert exc_info.value.method == 'subprocess.check_call'
        finally:
            blocker.deactivate()

    def it_blocks_subprocess_check_output_for_small_tests(self) -> None:
        """Verify patched subprocess.check_output raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                subprocess.check_output(['echo', 'test'])  # noqa: S607

            assert exc_info.value.method == 'subprocess.check_output'
        finally:
            blocker.deactivate()

    def it_blocks_os_system_for_small_tests(self) -> None:
        """Verify patched os.system raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                os.system('echo test')  # noqa: S605, S607

            assert exc_info.value.method == 'os.system'
        finally:
            blocker.deactivate()

    def it_blocks_os_popen_for_small_tests(self) -> None:
        """Verify patched os.popen raises SubprocessViolationError for small tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(SubprocessViolationError) as exc_info:
                os.popen('echo test')  # noqa: S605, S607

            assert exc_info.value.method == 'os.popen'
        finally:
            blocker.deactivate()

    def it_blocks_multiprocessing_process_for_small_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify patched multiprocessing.Process.start raises SubprocessViolationError for small tests."""
        original_process = multiprocessing.Process
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:

            def dummy_target() -> None:
                pass

            proc = multiprocessing.Process(target=dummy_target)

            # Mock the original start method so we don't actually spawn
            # The violation should happen before super().start() is called
            monkeypatch.setattr(original_process, 'start', lambda self: None)  # noqa: ARG005

            with pytest.raises(SubprocessViolationError) as exc_info:
                proc.start()

            assert exc_info.value.method == 'multiprocessing.Process'
            assert exc_info.value.command == 'dummy_target'
        finally:
            blocker.deactivate()


@pytest.mark.medium
class DescribeSubprocessPatchingBlockerIntegration:
    """Integration tests that actually execute subprocess calls for medium tests."""

    def it_allows_subprocess_run_for_medium_tests(self) -> None:
        """Verify patched subprocess.run delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            result = subprocess.run(['echo', 'test'], capture_output=True, text=True, check=False)  # noqa: S607

            assert 'test' in result.stdout
        finally:
            blocker.deactivate()

    def it_allows_subprocess_call_for_medium_tests(self) -> None:
        """Verify patched subprocess.call delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            exit_code = subprocess.call(['true'])  # noqa: S607

            assert exit_code == 0
        finally:
            blocker.deactivate()

    def it_allows_subprocess_check_call_for_medium_tests(self) -> None:
        """Verify patched subprocess.check_call delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            subprocess.check_call(['true'])  # noqa: S607
        finally:
            blocker.deactivate()

    def it_allows_subprocess_check_output_for_medium_tests(self) -> None:
        """Verify patched subprocess.check_output delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            output = subprocess.check_output(['echo', 'hello'], text=True)  # noqa: S607

            assert 'hello' in output
        finally:
            blocker.deactivate()

    def it_allows_subprocess_popen_for_medium_tests(self) -> None:
        """Verify patched subprocess.Popen delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            proc = subprocess.Popen(
                ['echo', 'popen_test'],  # noqa: S607
                stdout=subprocess.PIPE,
                text=True,
            )
            stdout, _ = proc.communicate()

            assert 'popen_test' in stdout
        finally:
            blocker.deactivate()

    def it_allows_os_system_for_medium_tests(self) -> None:
        """Verify patched os.system delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            exit_code = os.system('true')  # noqa: S605, S607

            assert exit_code == 0
        finally:
            blocker.deactivate()

    def it_allows_os_popen_for_medium_tests(self) -> None:
        """Verify patched os.popen delegates to original for medium tests."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            pipe = os.popen('echo popen_os_test')  # noqa: S605, S607
            output = pipe.read()
            pipe.close()

            assert 'popen_os_test' in output
        finally:
            blocker.deactivate()

    def it_allows_multiprocessing_process_for_medium_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify patched multiprocessing.Process.start delegates to original for medium tests.

        We mock the actual process start to avoid macOS spawn/pickling issues while
        still testing the blocking logic path for MEDIUM tests.
        """
        # Store references to original classes before patching
        original_process = multiprocessing.Process

        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:

            def dummy_target() -> None:
                pass

            # Create a process using the patched BlockingProcess
            proc = multiprocessing.Process(target=dummy_target)

            # Track whether super().start() was called
            start_called = []

            def mock_start(self: multiprocessing.Process) -> None:  # noqa: ARG001
                start_called.append(True)

            # Mock the original Process's start method to avoid pickling
            # The BlockingProcess.start() calls super().start() which we mock
            monkeypatch.setattr(original_process, 'start', mock_start)

            # Call start - this should go through BlockingProcess.start(), check permissions,
            # and then call super().start() (which is now mocked)
            proc.start()

            # Verify super().start() was called (meaning blocking logic allowed it)
            assert len(start_called) == 1
        finally:
            blocker.deactivate()


@pytest.mark.small
class DescribeOsExecInterception:
    """os.exec* must be reported, never delegated, when the test size forbids spawning.

    The exec family does not return -- it replaces the process image. Delegating after recording a
    violation destroys the process that would have reported it: the run stops mid-test, its output
    is truncated, and it exits with the status of whatever replaced it. That is how a suite which
    had completed 1 of 91 tests reported success.
    """

    def it_raises_instead_of_replacing_the_process_in_strict_mode(self) -> None:
        """A small test calling os.execv gets an error, and this process survives to see it."""
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        try:
            with pytest.raises(SubprocessViolationError):
                os.execv('/bin/echo', ['echo', 'test'])
        finally:
            blocker.deactivate()

    def it_also_raises_in_warn_mode(self) -> None:
        """WARN cannot mean "allow" here, because the call never comes back.

        Every other spawn this blocker intercepts is allowed to proceed under WARN. os.exec* is the
        exception, and deliberately so: allowing it would end the run.
        """
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
        try:
            with pytest.raises(SubprocessViolationError):
                os.execv('/bin/echo', ['echo', 'test'])
        finally:
            blocker.deactivate()

    def it_delegates_when_the_size_allows_spawning(self) -> None:
        """A medium test's exec is passed through untouched.

        The stub is installed BEFORE activate(), so the blocker stores it as the original and
        delegation is observable without this process actually being replaced.
        """
        calls = []
        real_execv = os.execv
        os.execv = lambda path, args: calls.append((path, tuple(args)))  # type: ignore[assignment]
        try:
            blocker = SubprocessPatchingBlocker()
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            try:
                os.execv('/bin/echo', ['echo', 'test'])
            finally:
                blocker.deactivate()
        finally:
            os.execv = real_execv  # type: ignore[assignment]

        assert calls == [('/bin/echo', ('echo', 'test'))]

    def it_restores_every_exec_entry_point_on_deactivate(self) -> None:
        """All eight exec names are put back, not just the one that was called."""
        originals = {name: getattr(os, name) for name in ('execv', 'execve', 'execvp', 'execvpe', 'execl', 'execle', 'execlp', 'execlpe')}
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        patched = {name: getattr(os, name) for name in originals}
        blocker.deactivate()

        assert all(patched[name] is not originals[name] for name in originals), 'not every exec name was patched'
        assert all(getattr(os, name) is originals[name] for name in originals), 'not every exec name was restored'


_FAKE_PID = 4242


def _fake_primitive(name: str, calls: list[str]) -> object:
    """Return a stand-in for os.<name> that records the call instead of creating a process."""
    result = (_FAKE_PID, 99) if name == 'forkpty' else _FAKE_PID

    def fake(*args: object, **kwargs: object) -> object:  # noqa: ARG001
        calls.append(name)
        return result

    return fake


_PRIMITIVE_CALLS: dict[str, Callable[[], object]] = {
    'posix_spawn': lambda: os.posix_spawn('/bin/true', ['/bin/true', '-x'], os.environ),
    'posix_spawnp': lambda: os.posix_spawnp('true', ['true', '-x'], os.environ),
    'fork': lambda: os.fork(),
    'forkpty': lambda: os.forkpty(),
}


@pytest.mark.small
class DescribeOsForkAndPosixSpawnInterception:
    """os.posix_spawn*, os.fork and os.forkpty create children directly and must be intercepted.

    Each primitive is replaced with a recording stub BEFORE activate(), so the blocker stores the
    stub as the original: a missed interception records a call instead of forking this process.
    `raising=False` lets the stub stand in on a platform that lacks the primitive.

    The stubs go through `pytest.MonkeyPatch.context()`, not the `monkeypatch` fixture: this
    suite's own process blocker has already patched these names for the call phase, and a fixture
    undoing at teardown would put that blocker's wrapper back after the plugin restored the real one.
    """

    @pytest.mark.parametrize('name', list(_PRIMITIVE_CALLS))
    def it_raises_before_the_child_exists_in_strict_mode(self, name: str) -> None:
        """A small test calling the primitive gets an error, and the real primitive never runs."""
        calls: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, name, _fake_primitive(name, calls), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            try:
                with pytest.raises(SubprocessViolationError) as exc_info:
                    _PRIMITIVE_CALLS[name]()
            finally:
                blocker.deactivate()

        assert exc_info.value.method == f'os.{name}'
        assert calls == []

    def it_reports_the_posix_spawn_path_and_arguments(self) -> None:
        """The violation names the executable and argv the test tried to run."""
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, 'posix_spawn', _fake_primitive('posix_spawn', []), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            try:
                with pytest.raises(SubprocessViolationError) as exc_info:
                    os.posix_spawn('/bin/sh', ['/bin/sh', '-c', 'true'], os.environ)
            finally:
                blocker.deactivate()

        assert exc_info.value.command == '/bin/sh'
        assert exc_info.value.command_args == ('-c', 'true')

    @pytest.mark.parametrize('name', list(_PRIMITIVE_CALLS))
    def it_records_and_delegates_in_warn_mode(self, name: str) -> None:
        """Unlike exec, these return, so WARN records one violation and lets the call proceed."""
        calls: list[str] = []
        violations: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, name, _fake_primitive(name, calls), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                _PRIMITIVE_CALLS[name]()
            finally:
                blocker.deactivate()

        assert calls == [name]
        assert len(violations) == 1
        assert f'os.{name}' in violations[0]

    @pytest.mark.parametrize('name', list(_PRIMITIVE_CALLS))
    def it_delegates_when_the_size_allows_spawning__control(self, name: str) -> None:
        """A medium test's call is passed through untouched.

        PASSES ON BASE: nothing wrapped these names before, so the call already reached the original.
        """
        calls: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, name, _fake_primitive(name, calls), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            try:
                _PRIMITIVE_CALLS[name]()
            finally:
                blocker.deactivate()

        assert calls == [name]

    def it_reports_an_os_spawn_once_although_it_forks_underneath__control(self) -> None:
        """os.spawn* is built on os.fork on POSIX; under WARN the one spawn is one violation, not two.

        PASSES ON BASE: os.fork was not wrapped, so nothing could report the spawn a second time.
        """
        calls: list[str] = []
        violations: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, 'fork', _fake_primitive('fork', calls), raising=False)
            # Stands in for the stdlib os.spawnv, which forks through the same module attribute.
            mp.setattr(os, 'spawnv', lambda _mode, _path, _args: os.fork())
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                pid = os.spawnv(os.P_NOWAIT, '/bin/true', ['true'])  # noqa: S606
            finally:
                blocker.deactivate()

        assert pid == _FAKE_PID
        assert calls == ['fork']
        assert len(violations) == 1
        assert 'os.spawnv' in violations[0]

    def it_does_not_report_a_pool_worker_launch_again__control(self) -> None:
        """A pool is reported at construction; the forks that start its workers are not reported again.

        PASSES ON BASE: os.fork was not wrapped, so a worker launch could not be reported at all.
        """
        # The defining module's class, which every pool instance launches through. The public name
        # may hold the plugin's own thread-monitor subclass while this test runs; point it back.
        pool_class = concurrent.futures.process.ProcessPoolExecutor
        launch = '_spawn_process'
        calls: list[str] = []
        violations: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(concurrent.futures, 'ProcessPoolExecutor', pool_class)
            mp.setattr(os, 'fork', _fake_primitive('fork', calls), raising=False)
            # Stands in for the stdlib worker launch, which forks through the same module attribute.
            mp.setattr(pool_class, launch, lambda _pool: os.fork(), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                pid = getattr(pool_class, launch)(object())
            finally:
                blocker.deactivate()

        assert pid == _FAKE_PID
        assert calls == ['fork']
        assert violations == []

    def it_reports_a_popen_once_although_it_posix_spawns_underneath__control(self) -> None:
        """Popen reaches os.posix_spawn on current CPython; under WARN the one Popen is one violation.

        PASSES ON BASE: os.posix_spawn was not wrapped, so nothing could report the Popen a second time.
        """
        calls: list[str] = []
        violations: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, 'posix_spawn', _fake_primitive('posix_spawn', calls), raising=False)
            # Stands in for the stdlib Popen.__init__, which spawns through the same module attribute.
            mp.setattr(
                subprocess.Popen,
                '__init__',
                lambda _self, *_a, **_kw: calls.append(str(os.posix_spawn('/bin/true', ['true'], {}))),
            )
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                subprocess.Popen(['true'])  # noqa: S607
            finally:
                blocker.deactivate()

        assert calls == ['posix_spawn', str(_FAKE_PID)]
        assert len(violations) == 1

    def it_reports_a_multiprocessing_start_once_although_it_forks_underneath__control(self) -> None:
        """The fork start method calls os.fork; under WARN the one Process is one violation.

        PASSES ON BASE: os.fork was not wrapped, so nothing could report the start a second time.
        """
        calls: list[str] = []
        violations: list[str] = []
        original_process = multiprocessing.Process
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, 'fork', _fake_primitive('fork', calls), raising=False)
            mp.setattr(original_process, 'start', lambda _self: os.fork())
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                multiprocessing.Process(target=print).start()
            finally:
                blocker.deactivate()

        assert calls == ['fork']
        assert len(violations) == 1
        assert 'multiprocessing.Process' in violations[0]

    def it_restores_every_primitive_on_deactivate(self) -> None:
        """All four primitives are put back, not just the one that was called."""
        names = [name for name in _PRIMITIVE_CALLS if hasattr(os, name)]
        originals = {name: getattr(os, name) for name in names}
        blocker = SubprocessPatchingBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        patched = {name: getattr(os, name) for name in names}
        blocker.deactivate()

        assert all(patched[name] is not originals[name] for name in names), 'not every primitive was patched'
        assert all(getattr(os, name) is originals[name] for name in names), 'not every primitive was restored'


@pytest.mark.medium
class DescribeOsPrimitivePassThroughAcrossThreads:
    """Medium because it starts a thread, which this suite's own monitor warns about in small tests."""

    def it_still_reports_a_fork_from_another_thread_while_one_thread_delegates(self) -> None:
        """The pass-through is per thread: a thread inside Popen does not excuse a fork elsewhere."""
        violations: list[str] = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(os, 'fork', _fake_primitive('fork', []), raising=False)
            blocker = SubprocessPatchingBlocker()
            blocker.violation_callback = lambda _kind, _nodeid, details, **_kw: violations.append(details)
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                with blocker._delegating():
                    worker = threading.Thread(target=os.fork)
                    worker.start()
                    worker.join()
            finally:
                blocker.deactivate()

        assert len(violations) == 1
        assert 'os.fork' in violations[0]


@pytest.mark.small
class DescribeProcessPoolPatchingAlongsideThreadMonitor:
    """The pool patches land on the real class whatever the thread monitor did to the public name.

    The thread monitor rebinds `concurrent.futures.ProcessPoolExecutor` to a subclass while it is
    active. Every case first points that name at the real class (the plugin's own monitor may hold
    it while this test runs) and pins the real class's attributes in a MonkeyPatch context, so a
    failing case cannot leave the class patched for the rest of the session.
    """

    @pytest.mark.parametrize('attribute', ['__init__', '_spawn_process'])
    @pytest.mark.parametrize('release', ['deactivate', 'reset'])
    def it_restores_the_real_pool_class_when_released_before_the_thread_monitor(
        self, release: str, attribute: str
    ) -> None:
        """Releasing the blocker while the monitor's subclass holds the name still restores the real class."""
        pool_class = concurrent.futures.process.ProcessPoolExecutor
        original = pool_class.__dict__[attribute]
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(concurrent.futures, 'ProcessPoolExecutor', pool_class)
            mp.setattr(pool_class, attribute, original)
            blocker = SubprocessPatchingBlocker()
            monitor = ThreadPatchingMonitor()
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            monitor.activate(TestSize.SMALL, EnforcementMode.WARN)
            try:
                getattr(blocker, release)()
            finally:
                monitor.deactivate()

            restored = pool_class.__dict__[attribute]

        assert restored is original

    def it_blocks_a_pool_imported_before_activation_when_the_thread_monitor_activated_first(self) -> None:
        """A blocker activated under the monitor still patches the class that early imports hold."""
        pool_class = concurrent.futures.process.ProcessPoolExecutor
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(concurrent.futures, 'ProcessPoolExecutor', pool_class)
            # Stands in for the real __init__, so the unfixed path does not build a real pool.
            mp.setattr(pool_class, '__init__', lambda _self, *_a, **_kw: None)
            mp.setattr(pool_class, '_spawn_process', pool_class.__dict__['_spawn_process'])
            monitor = ThreadPatchingMonitor()
            blocker = SubprocessPatchingBlocker()
            monitor.activate(TestSize.SMALL, EnforcementMode.WARN)
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            try:
                with pytest.raises(SubprocessViolationError):
                    pool_class()
            finally:
                blocker.deactivate()
                monitor.deactivate()
