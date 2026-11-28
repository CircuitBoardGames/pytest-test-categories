"""Production process blocker adapter using patching.

This module provides the production implementation of ProcessBlockerPort that
actually intercepts process spawning by patching subprocess and os modules.

The SubprocessPatchingBlocker follows hexagonal architecture principles:
- Implements the ProcessBlockerPort interface (port)
- Patches subprocess and os functions to intercept spawn attempts
- Raises SubprocessViolationError on unauthorized spawns
- Restores original functions on deactivation

Intercepted Entry Points:
- subprocess.Popen (and all subprocess convenience functions)
- subprocess.run
- subprocess.call
- subprocess.check_call
- subprocess.check_output
- os.system
- os.popen
- os.spawn* family (spawnl, spawnle, spawnlp, spawnlpe, spawnv, spawnve, spawnvp, spawnvpe)
- os.exec* family (execl, execle, execlp, execlpe, execv, execve, execvp, execvpe)
- os.posix_spawn, os.posix_spawnp
- os.fork, os.forkpty (and so pty.fork and pty.spawn, which are built on them)
- multiprocessing.Process
- concurrent.futures.ProcessPoolExecutor

Not intercepted: code that calls a C extension which forks or spawns on its own, such as the
private _posixsubprocess.fork_exec or a native library calling fork(2) directly. Those never pass
through a Python-level name this blocker can replace. Neither does a reference bound before
activation, such as `from os import fork` at import time: the blocker replaces the name on the
module, not the copies taken from it earlier.

Example:
    >>> blocker = SubprocessPatchingBlocker()
    >>> try:
    ...     blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
    ...     subprocess.run(['echo', 'hello'])  # Raises SubprocessViolationError
    ... finally:
    ...     blocker.deactivate()  # Restore original subprocess behavior

See Also:
    - ProcessBlockerPort: The abstract interface in ports/process.py
    - FakeProcessBlocker: Test adapter in adapters/fake_process.py
    - SocketPatchingNetworkBlocker: Similar production adapter pattern for network

"""

from __future__ import annotations

import concurrent.futures
import concurrent.futures.process
import contextlib
import multiprocessing
import os
import subprocess
import threading
from typing import (
    TYPE_CHECKING,
    Any,
)

from pydantic import Field

from pytest_test_categories.exceptions import SubprocessViolationError
from pytest_test_categories.ports.network import EnforcementMode
from pytest_test_categories.ports.process import ProcessBlockerPort
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Iterator,
    )


# The os.spawn* family. Unlike exec, these RETURN -- they fork and wait -- so they take the same
# warn/strict semantics as every other spawn here: WARN records and lets the call proceed.
_OS_SPAWN_NAMES = (
    'spawnl',
    'spawnle',
    'spawnlp',
    'spawnlpe',
    'spawnv',
    'spawnve',
    'spawnvp',
    'spawnvpe',
)

# The low-level primitives the higher-level entry points are built on: subprocess.Popen calls
# os.posix_spawn when it can, multiprocessing's fork start method and os.spawn* call os.fork, and
# pty.fork calls os.forkpty. They are intercepted for direct callers, and stay quiet when reached
# from inside another intercepted entry point, which has already reported the spawn.
_OS_POSIX_SPAWN_NAMES = (
    'posix_spawn',
    'posix_spawnp',
)

_OS_FORK_NAMES = (
    'fork',
    'forkpty',
)

# Every os.exec* entry point. All of them replace the current process image rather than returning,
# which is why they need handling distinct from every other spawn this blocker intercepts.
_OS_EXEC_NAMES = (
    'execv',
    'execve',
    'execvp',
    'execvpe',
    'execl',
    'execle',
    'execlp',
    'execlpe',
)
# ProcessPoolExecutor's worker launch: private to concurrent.futures, so looked up by name and optional.
_POOL_SPAWN_METHOD = '_spawn_process'


class SubprocessPatchingBlocker(ProcessBlockerPort):
    """Production adapter that patches subprocess/os to block process spawning.

    This adapter intercepts process spawning by patching:
    - subprocess.Popen (base class for all subprocess operations)
    - subprocess.run, call, check_call, check_output
    - os.system, os.popen
    - os.spawn* family
    - os.exec* family
    - os.posix_spawn, os.posix_spawnp
    - os.fork, os.forkpty
    - multiprocessing.Process
    - concurrent.futures.ProcessPoolExecutor

    The patching is reversible - deactivate() restores the original functions.

    Attributes:
        state: Current blocker state (inherited from ProcessBlockerPort).
        current_test_size: The test size set during activation.
        current_enforcement_mode: The enforcement mode set during activation.
        current_test_nodeid: The pytest node ID of the current test.

    Warning:
        This adapter modifies global state (subprocess, os modules). Always use
        in a try/finally block or context manager to ensure cleanup.

    Example:
        >>> blocker = SubprocessPatchingBlocker()
        >>> try:
        ...     blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        ...     subprocess.run(['ls'])  # Raises SubprocessViolationError
        ... finally:
        ...     blocker.deactivate()

    """

    current_test_size: TestSize | None = Field(default=None, description='Test size')
    current_enforcement_mode: EnforcementMode | None = Field(default=None, description='Enforcement mode')
    current_test_nodeid: str = Field(default='', description='Test node ID')

    def model_post_init(self, context: object, /) -> None:  # noqa: ARG002
        """Initialize post-Pydantic setup, storing references to original functions."""
        object.__setattr__(self, '_original_popen', None)
        object.__setattr__(self, '_original_run', None)
        object.__setattr__(self, '_original_call', None)
        object.__setattr__(self, '_original_check_call', None)
        object.__setattr__(self, '_original_check_output', None)
        object.__setattr__(self, '_original_os_system', None)
        object.__setattr__(self, '_original_os_popen', None)
        object.__setattr__(self, '_original_mp_process', None)
        object.__setattr__(self, '_process_pool_class', None)
        object.__setattr__(self, '_original_process_pool', None)
        object.__setattr__(self, '_original_pool_spawn_process', None)
        object.__setattr__(self, '_original_os_exec', {})
        object.__setattr__(self, '_original_os_spawn', {})
        object.__setattr__(self, '_original_os_primitives', {})
        object.__setattr__(self, '_delegation', threading.local())

    def _do_activate(self, test_size: TestSize, enforcement_mode: EnforcementMode) -> None:
        """Install subprocess/os wrappers to intercept process spawns.

        Installs wrapper functions that intercept process spawn attempts
        and check them against the test size restrictions.

        Args:
            test_size: The size category of the current test.
            enforcement_mode: How to handle violations.

        """
        self.current_test_size = test_size
        self.current_enforcement_mode = enforcement_mode

        # Store originals
        object.__setattr__(self, '_original_popen', subprocess.Popen)
        object.__setattr__(self, '_original_run', subprocess.run)
        object.__setattr__(self, '_original_call', subprocess.call)
        object.__setattr__(self, '_original_check_call', subprocess.check_call)
        object.__setattr__(self, '_original_check_output', subprocess.check_output)
        object.__setattr__(self, '_original_os_system', os.system)
        object.__setattr__(self, '_original_os_popen', os.popen)
        object.__setattr__(self, '_original_mp_process', multiprocessing.Process)
        # Pinned from the defining module, not the public name: the thread monitor rebinds
        # `concurrent.futures.ProcessPoolExecutor` to a subclass while it is active, so the name may
        # not be the real class now or at restore time. Patch and restore act on this one object.
        pool_class = concurrent.futures.process.ProcessPoolExecutor
        object.__setattr__(self, '_process_pool_class', pool_class)
        object.__setattr__(self, '_original_process_pool', pool_class.__init__)
        object.__setattr__(
            self,
            '_original_pool_spawn_process',
            getattr(pool_class, _POOL_SPAWN_METHOD, None),
        )
        object.__setattr__(self, '_original_os_exec', {name: getattr(os, name) for name in _OS_EXEC_NAMES})
        object.__setattr__(self, '_original_os_spawn', {name: getattr(os, name) for name in _OS_SPAWN_NAMES if hasattr(os, name)})
        object.__setattr__(
            self,
            '_original_os_primitives',
            {name: getattr(os, name) for name in (*_OS_POSIX_SPAWN_NAMES, *_OS_FORK_NAMES) if hasattr(os, name)},
        )

        # Install patches
        subprocess.Popen = self._create_patched_popen()  # type: ignore[misc,assignment]
        subprocess.run = self._create_patched_run()
        subprocess.call = self._create_patched_call()
        subprocess.check_call = self._create_patched_check_call()
        subprocess.check_output = self._create_patched_check_output()  # type: ignore[assignment]
        os.system = self._create_patched_os_system()  # type: ignore[assignment]
        os.popen = self._create_patched_os_popen()
        multiprocessing.Process = self._create_patched_mp_process()  # type: ignore[misc,assignment]
        pool_class.__init__ = self._create_patched_process_pool_init()  # type: ignore[method-assign]
        if object.__getattribute__(self, '_original_pool_spawn_process') is not None:
            patched_launch = self._create_patched_pool_spawn_process()
            setattr(pool_class, _POOL_SPAWN_METHOD, patched_launch)
        for exec_name in _OS_EXEC_NAMES:
            setattr(os, exec_name, self._create_patched_os_exec(exec_name))
        for spawn_name in object.__getattribute__(self, '_original_os_spawn'):
            setattr(os, spawn_name, self._create_patched_os_spawn(spawn_name))
        for primitive_name in object.__getattribute__(self, '_original_os_primitives'):
            if primitive_name in _OS_FORK_NAMES:
                setattr(os, primitive_name, self._create_patched_os_fork(primitive_name))
            else:
                setattr(os, primitive_name, self._create_patched_os_posix_spawn(primitive_name))

    def _do_deactivate(self) -> None:
        """Restore the original subprocess/os functions.

        Restores all the original functions that were saved during activation.

        """
        self._restore_originals()

    def _restore_originals(self) -> None:
        """Restore all original functions from stored references."""
        original_popen = object.__getattribute__(self, '_original_popen')
        if original_popen is not None:
            subprocess.Popen = original_popen  # type: ignore[misc]

        original_run = object.__getattribute__(self, '_original_run')
        if original_run is not None:
            subprocess.run = original_run

        original_call = object.__getattribute__(self, '_original_call')
        if original_call is not None:
            subprocess.call = original_call

        original_check_call = object.__getattribute__(self, '_original_check_call')
        if original_check_call is not None:
            subprocess.check_call = original_check_call

        original_check_output = object.__getattribute__(self, '_original_check_output')
        if original_check_output is not None:
            subprocess.check_output = original_check_output

        original_os_system = object.__getattribute__(self, '_original_os_system')
        if original_os_system is not None:
            os.system = original_os_system

        original_os_popen = object.__getattribute__(self, '_original_os_popen')
        if original_os_popen is not None:
            os.popen = original_os_popen

        original_mp_process = object.__getattribute__(self, '_original_mp_process')
        if original_mp_process is not None:
            multiprocessing.Process = original_mp_process  # type: ignore[misc]

        pool_class = object.__getattribute__(self, '_process_pool_class')
        original_process_pool = object.__getattribute__(self, '_original_process_pool')
        if pool_class is not None and original_process_pool is not None:
            pool_class.__init__ = original_process_pool
        self._restore_pool_spawn_process()

        original_os_exec = object.__getattribute__(self, '_original_os_exec')
        for exec_name, exec_fn in (original_os_exec or {}).items():
            setattr(os, exec_name, exec_fn)

        original_os_spawn = object.__getattribute__(self, '_original_os_spawn') or {}
        original_os_primitives = object.__getattribute__(self, '_original_os_primitives') or {}
        for spawn_name, spawn_fn in {**original_os_spawn, **original_os_primitives}.items():
            setattr(os, spawn_name, spawn_fn)

    @contextlib.contextmanager
    def _delegating(self) -> Iterator[None]:
        """Mark this thread as inside an intercepted entry point that has already been checked.

        Popen, os.spawn* and multiprocessing.Process reach os.posix_spawn or os.fork internally.
        Without this, a WARN-mode spawn through them would be recorded twice: once by the entry
        point the test called and again by the primitive under it. Thread-local, so a fork in
        another thread is still reported; per blocker, so nested blockers each report once.
        """
        delegation = object.__getattribute__(self, '_delegation')
        delegation.depth = getattr(delegation, 'depth', 0) + 1
        try:
            yield
        finally:
            delegation.depth -= 1

    def _is_delegating(self) -> bool:
        """Return True when this thread is inside an entry point this blocker already checked."""
        return getattr(object.__getattribute__(self, '_delegation'), 'depth', 0) > 0

    def _do_check_spawn_allowed(self, command: str, args: tuple[str, ...]) -> bool:  # noqa: ARG002
        """Check if process spawn is allowed by test size rules.

        Rules applied:
        - SMALL: Block all process spawning
        - MEDIUM/LARGE/XLARGE: Allow all process spawning

        Args:
            command: The command or executable to spawn.
            args: Arguments to pass to the command.

        Returns:
            True if the spawn is allowed, False if it should be blocked.

        """
        return self.current_test_size != TestSize.SMALL

    def _do_on_violation(
        self,
        command: str,
        args: tuple[str, ...],
        test_nodeid: str,
        method: str,
    ) -> None:
        """Handle a process spawn violation based on enforcement mode.

        Behavior:
        - STRICT: Record violation and raise SubprocessViolationError
        - WARN: Record violation, allow spawn to proceed
        - OFF: Do nothing

        Args:
            command: The attempted command.
            args: The attempted arguments.
            test_nodeid: The pytest node ID of the violating test.
            method: The spawn method used.

        Raises:
            SubprocessViolationError: If enforcement mode is STRICT.

        """
        is_strict = self.current_enforcement_mode == EnforcementMode.STRICT
        args_str = ' '.join(args) if args else ''
        details = f'Attempted subprocess via {method}: {command} {args_str}'.strip()

        # Record violation via callback if set
        if self.violation_callback is not None:
            callback = self.violation_callback
            if callable(callback):
                callback('process', test_nodeid, details, failed=is_strict)

        if is_strict:
            raise SubprocessViolationError(
                test_size=self.current_test_size,  # type: ignore[arg-type]
                test_nodeid=test_nodeid,
                command=command,
                command_args=args,
                method=method,
            )

    def reset(self) -> None:
        """Reset blocker to initial state, restoring original functions.

        This is safe to call regardless of current state.

        """
        self._restore_originals()

        # Clear stored references
        object.__setattr__(self, '_original_popen', None)
        object.__setattr__(self, '_original_run', None)
        object.__setattr__(self, '_original_call', None)
        object.__setattr__(self, '_original_check_call', None)
        object.__setattr__(self, '_original_check_output', None)
        object.__setattr__(self, '_original_os_system', None)
        object.__setattr__(self, '_original_os_popen', None)
        object.__setattr__(self, '_original_mp_process', None)
        object.__setattr__(self, '_process_pool_class', None)
        object.__setattr__(self, '_original_process_pool', None)
        object.__setattr__(self, '_original_pool_spawn_process', None)
        object.__setattr__(self, '_original_os_exec', {})
        object.__setattr__(self, '_original_os_spawn', {})
        object.__setattr__(self, '_original_os_primitives', {})

        super().reset()
        self.current_test_size = None
        self.current_enforcement_mode = None
        self.current_test_nodeid = ''

    def _extract_command_and_args(self, args_input: Any) -> tuple[str, tuple[str, ...]]:  # noqa: ANN401
        """Extract command and args from various input formats.

        Args:
            args_input: The args parameter from subprocess calls (str, list, tuple).

        Returns:
            Tuple of (command, args).

        """
        if isinstance(args_input, str):
            return args_input, ()
        if isinstance(args_input, (list, tuple)) and args_input:
            return str(args_input[0]), tuple(str(a) for a in args_input[1:])
        return str(args_input), ()

    def _create_patched_popen(self) -> type:
        """Create a Popen wrapper that intercepts process spawns.

        Returns:
            A Popen subclass that checks permissions before spawning.

        """
        blocker = self
        original_popen = object.__getattribute__(self, '_original_popen')

        class BlockingPopen(original_popen):  # type: ignore[valid-type,misc]
            """Popen wrapper that enforces process blocking rules."""

            def __init__(
                self,
                args: Any,  # noqa: ANN401
                *pargs: Any,  # noqa: ANN401
                **kwargs: Any,  # noqa: ANN401
            ) -> None:
                """Check permissions then delegate to actual Popen."""
                command, cmd_args = blocker._extract_command_and_args(args)  # noqa: SLF001

                if not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                    blocker._do_on_violation(  # noqa: SLF001
                        command, cmd_args, blocker.current_test_nodeid, 'subprocess.Popen'
                    )

                with blocker._delegating():  # noqa: SLF001
                    super().__init__(args, *pargs, **kwargs)

        return BlockingPopen

    def _create_patched_run(self) -> Callable[..., subprocess.CompletedProcess[Any]]:
        """Create a subprocess.run wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before running.

        """
        blocker = self
        original_run = object.__getattribute__(self, '_original_run')

        def patched_run(
            args: Any,  # noqa: ANN401
            *pargs: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> subprocess.CompletedProcess[Any]:
            """Check permissions then delegate to actual run."""
            command, cmd_args = blocker._extract_command_and_args(args)  # noqa: SLF001

            if not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    command, cmd_args, blocker.current_test_nodeid, 'subprocess.run'
                )

            return original_run(args, *pargs, **kwargs)  # type: ignore[no-any-return]

        return patched_run

    def _create_patched_call(self) -> Callable[..., int]:
        """Create a subprocess.call wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before calling.

        """
        blocker = self
        original_call = object.__getattribute__(self, '_original_call')

        def patched_call(
            args: Any,  # noqa: ANN401
            *pargs: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> int:
            """Check permissions then delegate to actual call."""
            command, cmd_args = blocker._extract_command_and_args(args)  # noqa: SLF001

            if not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    command, cmd_args, blocker.current_test_nodeid, 'subprocess.call'
                )

            return original_call(args, *pargs, **kwargs)  # type: ignore[no-any-return]

        return patched_call

    def _create_patched_check_call(self) -> Callable[..., int]:
        """Create a subprocess.check_call wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before calling.

        """
        blocker = self
        original_check_call = object.__getattribute__(self, '_original_check_call')

        def patched_check_call(
            args: Any,  # noqa: ANN401
            *pargs: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> int:
            """Check permissions then delegate to actual check_call."""
            command, cmd_args = blocker._extract_command_and_args(args)  # noqa: SLF001

            if not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    command, cmd_args, blocker.current_test_nodeid, 'subprocess.check_call'
                )

            return original_check_call(args, *pargs, **kwargs)  # type: ignore[no-any-return]

        return patched_check_call

    def _create_patched_check_output(self) -> Callable[..., bytes]:
        """Create a subprocess.check_output wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before calling.

        """
        blocker = self
        original_check_output = object.__getattribute__(self, '_original_check_output')

        def patched_check_output(
            args: Any,  # noqa: ANN401
            *pargs: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> bytes:
            """Check permissions then delegate to actual check_output."""
            command, cmd_args = blocker._extract_command_and_args(args)  # noqa: SLF001

            if not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    command, cmd_args, blocker.current_test_nodeid, 'subprocess.check_output'
                )

            return original_check_output(args, *pargs, **kwargs)  # type: ignore[no-any-return]

        return patched_check_output

    def _create_patched_os_system(self) -> Callable[[str], int]:
        """Create an os.system wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before calling.

        """
        blocker = self
        original_os_system = object.__getattribute__(self, '_original_os_system')

        def patched_os_system(command: str) -> int:
            """Check permissions then delegate to actual os.system."""
            if not blocker._do_check_spawn_allowed(command, ()):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    command, (), blocker.current_test_nodeid, 'os.system'
                )

            return original_os_system(command)  # type: ignore[no-any-return]

        return patched_os_system

    def _create_patched_process_pool_init(self) -> Callable[..., None]:
        """Wrap ProcessPoolExecutor.__init__ so pools are reported as process spawns.

        MUTATES THE CLASS RATHER THAN REBINDING THE NAME. Test modules write
        `from concurrent.futures import ProcessPoolExecutor` at import time, which binds the class
        object before any blocker activates -- so replacing the module attribute is invisible to
        them. Patching __init__ on the class itself reaches every reference, however it was
        imported. The class is the one pinned at activation from `concurrent.futures.process`, never
        whatever the public name points at: the thread monitor rebinds that name to a subclass, and
        patching or restoring through it would leave the real class patched or unpatched depending
        on which adapter activated and released first.

        AND AT CONSTRUCTION, NOT AT SUBMIT: a pool touches the filesystem (semaphores, shared
        memory) before it starts a process, so without this the filesystem blocker reported first
        and a process-pool violation surfaced as a FILESYSTEM violation -- the first symptom rather
        than the cause.

        Returns:
            A replacement __init__ that checks permissions before delegating.

        """
        blocker = self
        original_init = object.__getattribute__(self, '_original_process_pool')

        def patched_init(pool_self: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            """Check permissions then delegate to the real __init__."""
            if not blocker._do_check_spawn_allowed('ProcessPoolExecutor', ()):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    'ProcessPoolExecutor',
                    (),
                    blocker.current_test_nodeid,
                    'concurrent.futures.ProcessPoolExecutor',
                )

            original_init(pool_self, *args, **kwargs)

        return patched_init

    def _restore_pool_spawn_process(self) -> None:
        """Put the pool's worker-launch method back on the pinned class, where this Python has one."""
        pool_class = object.__getattribute__(self, '_process_pool_class')
        original = object.__getattribute__(self, '_original_pool_spawn_process')
        if pool_class is not None and original is not None:
            setattr(pool_class, _POOL_SPAWN_METHOD, original)

    def _create_patched_pool_spawn_process(self) -> Callable[..., Any]:
        """Mark a pool's worker launch as delegated, so its forks are not reported again.

        The pool was reported once, at construction. Its workers start later, through the start
        method's own Process class (not the patched multiprocessing.Process), and each one reaches
        the patched os.fork or os.posix_spawn: without this a WARN-mode pool of N workers is 1 + N
        violations. `_spawn_process` is private to concurrent.futures; where a Python version has
        no such method this patch is skipped and the extra reports come back, nothing worse.
        """
        blocker = self
        original_spawn_process = object.__getattribute__(self, '_original_pool_spawn_process')

        def patched_spawn_process(pool_self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Launch the worker with the low-level wrappers passing through."""
            with blocker._delegating():  # noqa: SLF001
                return original_spawn_process(pool_self, *args, **kwargs)

        return patched_spawn_process

    def _create_patched_os_spawn(self, name: str) -> Callable[..., Any]:
        """Create an os.spawn* wrapper that intercepts process spawns.

        These return, unlike os.exec*, so they follow the ordinary rules: STRICT raises through
        _do_on_violation, WARN records and allows the spawn to proceed.

        Args:
            name: The os.spawn* function being wrapped.

        Returns:
            A wrapper that checks permissions before delegating.

        """
        blocker = self

        def patched_os_spawn(mode: Any, path: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check permissions then delegate to the real os.spawn*."""
            original = object.__getattribute__(blocker, '_original_os_spawn')[name]
            command = str(path)
            if not blocker._do_check_spawn_allowed(command, ()):  # noqa: SLF001
                blocker._do_on_violation(command, (), blocker.current_test_nodeid, f'os.{name}')  # noqa: SLF001

            with blocker._delegating():  # noqa: SLF001
                return original(mode, path, *args, **kwargs)

        return patched_os_spawn

    def _create_patched_os_posix_spawn(self, name: str) -> Callable[..., Any]:
        """Create an os.posix_spawn/os.posix_spawnp wrapper that intercepts process spawns.

        These return the child's pid, so they follow the ordinary rules: STRICT raises through
        _do_on_violation, WARN records and allows the spawn to proceed. A call made by
        subprocess.Popen on this thread was already checked there and is passed straight through.

        Args:
            name: The os.posix_spawn* function being wrapped.

        Returns:
            A wrapper that checks permissions before delegating.

        """
        blocker = self

        def patched_os_posix_spawn(path: Any, argv: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check permissions then delegate to the real os.posix_spawn*."""
            original = object.__getattribute__(blocker, '_original_os_primitives')[name]
            command = str(path)
            _, cmd_args = blocker._extract_command_and_args(argv)  # noqa: SLF001
            if not blocker._is_delegating() and not blocker._do_check_spawn_allowed(command, cmd_args):  # noqa: SLF001
                blocker._do_on_violation(command, cmd_args, blocker.current_test_nodeid, f'os.{name}')  # noqa: SLF001

            return original(path, argv, *args, **kwargs)

        return patched_os_posix_spawn

    def _create_patched_os_fork(self, name: str) -> Callable[..., Any]:
        """Create an os.fork/os.forkpty wrapper that intercepts process creation.

        STRICT raises before any child exists. WARN records and forks, like every other spawn
        here that returns. A fork made by os.spawn* or multiprocessing.Process on this thread was
        already checked there and is passed straight through.

        Args:
            name: The os.fork* function being wrapped.

        Returns:
            A wrapper that checks permissions before delegating.

        """
        blocker = self

        def patched_os_fork(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check permissions then delegate to the real os.fork*."""
            original = object.__getattribute__(blocker, '_original_os_primitives')[name]
            if not blocker._is_delegating() and not blocker._do_check_spawn_allowed(name, ()):  # noqa: SLF001
                blocker._do_on_violation(name, (), blocker.current_test_nodeid, f'os.{name}')  # noqa: SLF001

            return original(*args, **kwargs)

        return patched_os_fork

    def _create_patched_os_exec(self, name: str) -> Callable[..., Any]:
        """Create an os.exec* wrapper that reports instead of replacing this process.

        THE EXEC FAMILY IS THE ONE CASE WHERE "WARN AND ALLOW" CANNOT BE IMPLEMENTED. os.execv and
        its siblings never return -- they replace the process image. Delegating to the original
        after recording a violation destroys the very process that was going to report it: the run
        stops mid-test, its output is truncated, and it exits with the status of whatever replaced
        it.

        That is measured, not hypothetical. This project's own BDD scenario for os.execv called it
        for real, because the exec family was documented as not intercepted, and the exit status of
        the /bin/echo that replaced pytest -- zero -- made a run that had completed 1 of 91 tests
        look like a run that had passed.

        So when the spawn is not allowed for the current test size, this raises in EVERY
        enforcement mode, WARN included. When it is allowed, it delegates untouched.

        Args:
            name: The os.exec* function being wrapped.

        Returns:
            A wrapper that raises rather than replacing the process.

        """
        blocker = self

        def patched_os_exec(path: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Report the exec attempt rather than replacing this process."""
            original = object.__getattribute__(blocker, '_original_os_exec')[name]
            command = str(path)
            if blocker._do_check_spawn_allowed(command, ()):  # noqa: SLF001
                return original(path, *args, **kwargs)

            blocker._do_on_violation(command, (), blocker.current_test_nodeid, f'os.{name}')  # noqa: SLF001
            # Reached only in WARN/OFF, where _do_on_violation returns. There is no "allow"
            # branch for a call that never comes back -- see the docstring.
            raise SubprocessViolationError(
                test_size=blocker.current_test_size,  # type: ignore[arg-type]
                test_nodeid=blocker.current_test_nodeid,
                command=command,
                command_args=(),
                method=f'os.{name}',
            )

        return patched_os_exec

    def _create_patched_os_popen(self) -> Callable[..., Any]:
        """Create an os.popen wrapper that intercepts process spawns.

        Returns:
            A wrapper function that checks permissions before calling.

        """
        blocker = self
        original_os_popen = object.__getattribute__(self, '_original_os_popen')

        def patched_os_popen(
            cmd: str,
            *pargs: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> Any:  # noqa: ANN401
            """Check permissions then delegate to actual os.popen."""
            if not blocker._do_check_spawn_allowed(cmd, ()):  # noqa: SLF001
                blocker._do_on_violation(  # noqa: SLF001
                    cmd, (), blocker.current_test_nodeid, 'os.popen'
                )

            return original_os_popen(cmd, *pargs, **kwargs)

        return patched_os_popen

    def _create_patched_mp_process(self) -> type:
        """Create a multiprocessing.Process wrapper that intercepts process spawns.

        Returns:
            A Process subclass that checks permissions before starting.

        """
        blocker = self
        original_mp_process = object.__getattribute__(self, '_original_mp_process')

        class BlockingProcess(original_mp_process):  # type: ignore[valid-type,misc]
            """Process wrapper that enforces process blocking rules."""

            _is_blocking_process = True

            def __reduce_ex__(self, protocol: Any) -> Any:  # noqa: ANN401
                """Pickle as the first unpatched Process class, which pickle can find by import path.

                forkserver (Python 3.14's Linux default) pickles the Process it starts, and this
                class is local to a method, so `start()` raised PicklingError before any process
                existed. The child only runs the target, so it needs no wrapper. Blockers nest (the
                plugin's own around a test's), so skip every wrapper, not just this one.
                """
                import copyreg  # noqa: PLC0415

                reduced = super().__reduce_ex__(protocol)
                plain = next(c for c in type(self).__mro__ if not c.__dict__.get('_is_blocking_process'))
                # NOT copyreg.__newobj__: the C pickler requires its first argument to BE the pickled
                # object's class, which is the local one. `_reconstructor` builds `plain` bare, and the
                # state that follows is applied exactly as before.
                return (copyreg._reconstructor, (plain, object, None), *reduced[2:])  # noqa: SLF001

            def start(self) -> None:
                """Check permissions then delegate to actual start."""
                target = getattr(self, '_target', None) or getattr(self, 'target', None)
                target_name = getattr(target, '__name__', str(target)) if target else 'Process'

                if not blocker._do_check_spawn_allowed(target_name, ()):  # noqa: SLF001
                    blocker._do_on_violation(  # noqa: SLF001
                        target_name, (), blocker.current_test_nodeid, 'multiprocessing.Process'
                    )

                with blocker._delegating():  # noqa: SLF001
                    super().start()

        return BlockingProcess
