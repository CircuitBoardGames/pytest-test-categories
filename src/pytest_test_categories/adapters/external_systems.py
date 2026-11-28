"""Production external systems detector adapter using code and sys.modules inspection.

This module provides the production implementation of ExternalSystemsDetectorPort
that detects external system usage by the code a test runs and by sys.modules.

The ExternalSystemsDetector follows hexagonal architecture principles:
- Implements the ExternalSystemsDetectorPort interface (port)
- Inspects test and fixture bytecode, and sys.modules, to detect use of testcontainers, docker, etc.
- Emits pytest warnings when external systems are detected in medium tests

Detection Strategy:
1. Static usage: inspect the bytecode of the test function and of the fixture
   functions it used (set via ``current_test_callables``). A test uses an
   external system when that code imports one of the packages, or references a
   global name bound to a module, class or object from one of them. Functions,
   classes and class instances defined in the same module are followed, as are
   attributes read from ``self``/``cls`` (``self.helper()`` in a test class).
2. Dynamic imports: snapshot sys.modules keys before the test and report external
   system packages imported for the first time while it ran (for example via
   ``importlib.import_module`` or a third-party helper).

Static usage is what catches the common case: test modules and conftest files
import docker/testcontainers at top level during collection, long before any
per-test snapshot, so a snapshot diff alone never sees those imports.

Limits: this is best-effort static inspection, not complete detection. Helpers
imported from other modules, objects passed in as arguments, attributes of other
objects, and code reached through ``getattr``/``eval`` are not followed.

Detected Packages:
- testcontainers (testcontainers-python for containerized testing)
- docker (docker SDK for Python)

Example:
    >>> detector = ExternalSystemsDetector()
    >>> try:
    ...     detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
    ...     # Test runs, imports testcontainers
    ...     detected = detector.check_external_systems_detected()
    ...     if detected:
    ...         detector.on_external_systems_detected(detected, 'test::fn')
    ... finally:
    ...     detector.deactivate()

See Also:
    - ExternalSystemsDetectorPort: The abstract interface in ports/external_systems.py
    - FakeExternalSystemsDetector: Test adapter in adapters/fake_external_systems.py
    - DatabasePatchingBlocker: Similar production adapter pattern

"""

from __future__ import annotations

import dis
import inspect
import sys
import types
import warnings

from pydantic import Field

from pytest_test_categories.ports.external_systems import (
    EXTERNAL_SYSTEM_PACKAGES,
    ExternalSystemsDetectorPort,
)
from pytest_test_categories.ports.network import (
    BlockerState,
    EnforcementMode,
)
from pytest_test_categories.types import TestSize


class ExternalSystemsWarning(UserWarning):
    """Warning category for external systems detection in medium tests.

    This warning is emitted when a medium test imports packages that suggest
    use of external containerized systems (testcontainers, docker SDK, etc.).

    Per Google's test sizes table, external systems are "Discouraged" for
    medium tests, so this is a warning rather than an error.

    Example:
        >>> import warnings
        >>> warnings.warn(
        ...     'Medium test uses external systems',
        ...     ExternalSystemsWarning
        ... )

    """


class ExternalSystemsDetector(ExternalSystemsDetectorPort):
    """Production adapter that inspects sys.modules to detect external systems.

    This adapter detects external system usage from the code the test runs
    (the test function and its fixtures) and from packages newly imported
    into sys.modules during the test. When external system packages are
    detected in medium tests, it emits a warning.

    Attributes:
        state: Current detector state (inherited from ExternalSystemsDetectorPort).
        current_test_size: The test size set during activation.
        current_enforcement_mode: The enforcement mode set during activation.
        current_test_nodeid: The pytest node ID of the current test.
        current_test_callables: The test function and fixture functions to inspect.
        _modules_snapshot: Snapshot of sys.modules keys before test execution.

    Example:
        >>> detector = ExternalSystemsDetector()
        >>> detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        >>> # Test imports testcontainers
        >>> detected = detector.check_external_systems_detected()
        >>> if detected:
        ...     detector.on_external_systems_detected(detected, 'test::fn')
        >>> detector.deactivate()

    """

    current_test_size: TestSize | None = Field(default=None, description='Test size')
    current_enforcement_mode: EnforcementMode | None = Field(default=None, description='Enforcement mode')
    current_test_nodeid: str = Field(default='', description='Test node ID')
    current_test_callables: tuple[object, ...] = Field(
        default=(),
        description='Test function and fixture functions whose code is inspected for external system usage',
    )

    def model_post_init(self, context: object, /) -> None:  # noqa: ARG002
        """Initialize post-Pydantic setup, storing reference to modules snapshot."""
        object.__setattr__(self, '_modules_snapshot', set())

    def _do_activate(
        self,
        test_size: TestSize,
        enforcement_mode: EnforcementMode,
    ) -> None:
        """Snapshot sys.modules before test execution.

        Args:
            test_size: The size category of the current test.
            enforcement_mode: How to handle detections.

        """
        self.current_test_size = test_size
        self.current_enforcement_mode = enforcement_mode
        # Snapshot current modules to detect new imports during test
        object.__setattr__(self, '_modules_snapshot', set(sys.modules.keys()))

    def _do_deactivate(self) -> None:
        """Clear the modules snapshot and the inspected callables."""
        object.__setattr__(self, '_modules_snapshot', set())
        self.current_test_callables = ()

    def _do_check_external_systems_detected(self) -> set[str]:
        """Detect external system packages used by the current test.

        Combines two signals:
        - packages the test's code (test function and fixtures) imports or
          references, regardless of when they were first imported; and
        - packages newly imported into sys.modules since activation.

        Returns:
            Set of detected external system package names.

        """
        snapshot: set[str] = object.__getattribute__(self, '_modules_snapshot')
        new_modules = set(sys.modules.keys()) - snapshot

        detected = {top for top in map(_top_level_package, new_modules) if top in EXTERNAL_SYSTEM_PACKAGES}
        detected |= _packages_used_by(self.current_test_callables)
        return detected

    def _do_on_external_systems_detected(
        self,
        packages: set[str],
        test_nodeid: str,
    ) -> None:
        """Emit a pytest warning for detected external systems.

        This emits a UserWarning that pytest will capture and report.
        The warning includes guidance on suppressing or addressing the issue.

        Args:
            packages: The detected package names.
            test_nodeid: The pytest node ID of the test.

        """
        if self.current_enforcement_mode == EnforcementMode.OFF:
            return

        packages_str = ', '.join(sorted(packages))
        warning_message = (
            f"Medium test '{test_nodeid}' uses external system packages: {packages_str}. "
            'Per Google test sizes, external systems are DISCOURAGED for medium tests. '
            'Options:\n'
            '  1. Add @pytest.mark.medium(allow_external_systems=True) to suppress this warning\n'
            '  2. Move test to @pytest.mark.large if this is integration testing\n'
            '  3. Use mocks/fakes instead of real containers for faster, more reliable tests\n'
            'See: https://testing.googleblog.com/2010/12/test-sizes.html'
        )

        # Emit warning for both WARN and STRICT modes
        # External systems are DISCOURAGED (not prohibited) so always warn, never error
        if self.current_enforcement_mode in (EnforcementMode.WARN, EnforcementMode.STRICT):
            warnings.warn(warning_message, ExternalSystemsWarning, stacklevel=2)

    def reset(self) -> None:
        """Reset detector to initial state, clearing snapshot.

        This is safe to call regardless of current state.

        """
        object.__setattr__(self, '_modules_snapshot', set())
        super().reset()
        self.current_test_size = None
        self.current_enforcement_mode = None
        self.current_test_nodeid = ''
        self.current_test_callables = ()

    @property
    def is_active(self) -> bool:
        """Check if detector is currently active.

        Returns:
            True if detector is in ACTIVE state, False otherwise.

        """
        return self.state == BlockerState.ACTIVE


def _top_level_package(module_name: str) -> str:
    """Return the top-level package of a dotted module name."""
    return module_name.partition('.')[0]


def _external_package_of(value: object) -> str | None:
    """Return the external system package a value belongs to, if any.

    Modules are matched by name; functions and classes by their defining
    module; any other object by the module of its type. Attribute access on
    the object itself is avoided so proxies with custom lookups are not
    triggered.
    """
    if isinstance(value, types.ModuleType):
        owner = value.__name__
    elif isinstance(value, (type, types.FunctionType, types.BuiltinFunctionType)):
        owner = value.__module__
    else:
        owner = type(value).__module__
    top_level = _top_level_package(owner) if isinstance(owner, str) else ''
    return top_level if top_level in EXTERNAL_SYSTEM_PACKAGES else None


def _as_function(candidate: object) -> types.FunctionType | None:
    """Return the plain Python function behind a function, method, static/class method or property.

    Decorators that set ``__wrapped__`` (functools.wraps) are unwrapped so the
    decorated function's own code is inspected. Anything else yields None.
    """
    if isinstance(candidate, property):
        candidate = candidate.fget
    if isinstance(candidate, (types.MethodType, staticmethod, classmethod)):
        candidate = candidate.__func__
    if not isinstance(candidate, types.FunctionType):
        return None
    try:
        unwrapped = inspect.unwrap(candidate)
    except ValueError:
        return candidate
    return unwrapped if isinstance(unwrapped, types.FunctionType) else candidate


def _owner_class(candidate: object, function: types.FunctionType) -> type | None:
    """Return the class whose ``self``/``cls`` the function's first argument is, if any.

    A bound method knows its instance (or class, for a classmethod). A plain
    function, such as a fixture or test method defined in a class, is resolved
    through its qualified name in its module. Static methods and functions
    defined inside other functions have no owner.
    """
    if isinstance(candidate, types.MethodType):
        bound = candidate.__self__
        return bound if isinstance(bound, type) else type(bound)
    *class_path, name = function.__qualname__.split('.')
    if not class_path or '<locals>' in class_path:
        return None
    owner = function.__globals__.get(class_path[0])
    for part in class_path[1:]:
        owner = vars(owner).get(part) if isinstance(owner, type) else None
    if not isinstance(owner, type) or isinstance(vars(owner).get(name), staticmethod):
        return None
    return owner


def _imported_packages(code: types.CodeType) -> set[str]:
    """Return external system packages imported by absolute imports in *code*."""
    detected: set[str] = set()
    instructions = list(dis.get_instructions(code))
    for index, instruction in enumerate(instructions):
        if instruction.opname != 'IMPORT_NAME':
            continue
        # The import level is the constant pushed two instructions earlier;
        # level > 0 means a relative import, which never names an installed package.
        level = instructions[index - 2].argval if index >= 2 else 0  # noqa: PLR2004
        top_level = _top_level_package(str(instruction.argval))
        if level == 0 and top_level in EXTERNAL_SYSTEM_PACKAGES:
            detected.add(top_level)
    return detected


def _global_names(code: types.CodeType) -> set[str]:
    """Return the global names *code* loads."""
    return {
        str(instruction.argval)
        for instruction in dis.get_instructions(code)
        if instruction.opname in {'LOAD_GLOBAL', 'LOAD_NAME'}
    }


_SINGLE_LOCAL_LOADS = frozenset({'LOAD_FAST', 'LOAD_FAST_CHECK', 'LOAD_FAST_BORROW', 'LOAD_DEREF'})
_PAIRED_LOCAL_LOADS = frozenset({'LOAD_FAST_LOAD_FAST', 'LOAD_FAST_BORROW_LOAD_FAST_BORROW'})
_ATTRIBUTE_LOADS = frozenset({'LOAD_ATTR', 'LOAD_METHOD'})


def _attributes_of_local(code: types.CodeType, local_name: str) -> set[str]:
    """Return the attribute names *code* loads directly from the local *local_name* (e.g. ``self.x``)."""
    names: set[str] = set()
    previous: dis.Instruction | None = None
    for instruction in dis.get_instructions(code):
        if previous is not None and instruction.opname in _ATTRIBUTE_LOADS:
            loaded = previous.argval
            if previous.opname in _PAIRED_LOCAL_LOADS and isinstance(loaded, tuple):
                loaded = loaded[-1]
            if previous.opname in _SINGLE_LOCAL_LOADS | _PAIRED_LOCAL_LOADS and loaded == local_name:
                names.add(str(instruction.argval))
        previous = instruction
    return names


def _nested_code(code: types.CodeType) -> list[types.CodeType]:
    """Return code objects nested in *code* (inner functions, lambdas, comprehensions)."""
    return [const for const in code.co_consts if isinstance(const, types.CodeType)]


def _packages_used_by(callables: tuple[object, ...]) -> set[str]:
    """Return the external system packages the given callables use.

    Best-effort static inspection, not complete detection. Each function's
    bytecode (including nested functions and lambdas) is scanned for imports of
    external system packages and for global names bound to external system
    modules, classes, functions or objects. The scan follows:

    - functions, classes and instances of classes defined in the same module
      as the code that references them (every method of such a class is scanned);
    - attributes the code reads from its own ``self``/``cls`` argument, such as
      ``self.helper()`` in a test class, looked up on the owning class.

    It does not follow helpers imported from other modules, objects passed in
    as arguments, attributes of other objects, or code reached through
    ``getattr``/``eval``. Library code outside the function's own module is not
    followed.
    """
    detected: set[str] = set()
    pending: list[tuple[types.FunctionType, type | None]] = []
    for candidate in callables:
        function = _as_function(candidate)
        if function is not None:
            pending.append((function, _owner_class(candidate, function)))
    seen: set[int] = set()
    while pending:
        function, owner = pending.pop()
        if id(function) in seen:
            continue
        seen.add(id(function))
        code = function.__code__
        self_name = code.co_varnames[0] if owner is not None and code.co_argcount else None
        namespace = function.__globals__
        codes = [code]
        while codes:
            current = codes.pop()
            codes.extend(_nested_code(current))
            detected |= _imported_packages(current)
            values = [namespace[name] for name in _global_names(current) if name in namespace]
            for value in values:
                package = _external_package_of(value)
                if package is not None:
                    detected.add(package)
                else:
                    detected |= _follow_local(value, namespace, pending)
            if owner is not None and self_name is not None:
                for attribute in _attributes_of_local(current, self_name):
                    detected |= _scan_member(inspect.getattr_static(owner, attribute, None), owner, pending)
    return detected


def _scan_member(member: object, owner: type, pending: list[tuple[types.FunctionType, type | None]]) -> set[str]:
    """Queue a class member's function for scanning, or report the external package it belongs to."""
    function = _as_function(member)
    if function is not None:
        pending.append((function, None if isinstance(member, staticmethod) else owner))
        return set()
    package = _external_package_of(member)
    return {package} if package is not None else set()


def _follow_local(
    value: object,
    namespace: dict[str, object],
    pending: list[tuple[types.FunctionType, type | None]],
) -> set[str]:
    """Queue the code behind *value* when it is defined in the module owning *namespace*.

    A plain function is queued as is. A class, or an instance of a class,
    defined in that module has every method queued (with the class as the
    owner of ``self``), and class attributes bound to external system objects
    are reported. Returns the external system packages found directly.
    """
    if not isinstance(value, (type, types.FunctionType, types.MethodType, types.ModuleType)):
        value = type(value)
    if isinstance(value, type):
        if value.__module__ != namespace.get('__name__'):
            return set()
        detected: set[str] = set()
        for member in vars(value).values():
            detected |= _scan_member(member, value, pending)
        return detected
    function = _as_function(value)
    if function is not None and function.__globals__ is namespace:
        pending.append((function, _owner_class(value, function)))
    return set()
