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
   external system when that code imports one of the packages (with an import
   statement, or by calling ``pytest.importorskip``, ``importlib.import_module``
   or ``__import__`` with a literal name), or references a global name bound to
   a module, class or object from one of them. Functions, classes and class
   instances defined in the same module are followed (with the methods of their
   same-module base classes), as are functions decorated with ``functools.wraps``,
   ``functools.lru_cache`` or ``functools.cache``, functions held in a closure
   (how pytest runs ``setup_method``/``setup_class``), and attributes read from
   ``self``/``cls`` (``self.helper()`` in a test class).
2. Dynamic imports: snapshot sys.modules keys before the test and report external
   system packages imported for the first time while it ran (for example via
   a third-party helper).

Static usage is what catches the common case: test modules and conftest files
import docker/testcontainers at top level during collection, long before any
per-test snapshot, so a snapshot diff alone never sees those imports.

Cost: each code object is disassembled once per process and its facts are cached
(see ``_code_facts``); later tests only repeat the cheap name lookups.

Limits: this is best-effort static inspection, not complete detection. Helpers
and base classes imported from other modules, objects passed in as arguments,
attributes of other objects, decorators that do not set ``__wrapped__``,
import functions called with a computed module name, and code reached through
``getattr``/``eval`` are not followed.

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
import functools
import inspect
import itertools
import sys
import types
import warnings
import weakref
from typing import NamedTuple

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

    A property or ``functools.cached_property`` yields its getter. Decorators
    that set ``__wrapped__`` (``functools.wraps``, ``functools.lru_cache``,
    ``functools.cache``) are unwrapped so the decorated function's own code is
    inspected. Anything else yields None.
    """
    if isinstance(candidate, property):
        candidate = candidate.fget
    elif isinstance(candidate, functools.cached_property):
        candidate = candidate.func
    if isinstance(candidate, (types.MethodType, staticmethod, classmethod)):
        candidate = candidate.__func__
    return _innermost_function(candidate)


def _innermost_function(candidate: object) -> types.FunctionType | None:
    """Return the innermost Python function on the ``__wrapped__`` chain that starts at *candidate*.

    ``__wrapped__`` is looked up statically, so objects with custom attribute
    lookups are not triggered (a function's own ``__dict__`` is read directly,
    which is what ``functools.update_wrapper`` writes and is much cheaper). The
    walk stops at a cycle or at the end of the chain; a function that wraps a
    builtin keeps its own code.
    """
    function = candidate if isinstance(candidate, types.FunctionType) else None
    seen = {id(candidate)}
    current = candidate
    while True:
        if isinstance(current, types.FunctionType):
            wrapped = current.__dict__.get('__wrapped__')
        else:
            wrapped = inspect.getattr_static(current, '__wrapped__', None)
        if wrapped is None or id(wrapped) in seen:
            return function
        seen.add(id(wrapped))
        current = wrapped
        if isinstance(current, types.FunctionType):
            function = current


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


_GLOBAL_LOADS = frozenset({'LOAD_GLOBAL', 'LOAD_NAME'})
_SINGLE_LOCAL_LOADS = frozenset({'LOAD_FAST', 'LOAD_FAST_CHECK', 'LOAD_FAST_BORROW', 'LOAD_DEREF'})
_PAIRED_LOCAL_LOADS = frozenset({'LOAD_FAST_LOAD_FAST', 'LOAD_FAST_BORROW_LOAD_FAST_BORROW'})
_ATTRIBUTE_LOADS = frozenset({'LOAD_ATTR', 'LOAD_METHOD'})
# Functions that import the module named by their first argument, and the instructions that load one.
_IMPORT_FUNCTIONS = frozenset({'importorskip', 'import_module', '__import__'})
_CALLABLE_LOADS = _GLOBAL_LOADS | _SINGLE_LOCAL_LOADS | _ATTRIBUTE_LOADS
# Instructions that may sit between loading a callable and loading its first argument (3.11-3.14).
_CALL_PREAMBLE = frozenset({'PUSH_NULL', 'NOP', 'EXTENDED_ARG', 'CACHE'})


class _CodeFacts(NamedTuple):
    """What one disassembly of a code object tells the scan; it depends on the code object only."""

    packages: frozenset[str]
    """External system packages the code imports by statement."""
    called_imports: frozenset[str]
    """Modules of external system packages named by a literal in an import function call; one counts once loaded."""
    global_names: frozenset[str]
    """Global names the code loads."""
    local_attributes: frozenset[tuple[str, str]]
    """(local name, attribute) pairs for attributes loaded directly from a local, e.g. ('self', 'helper')."""
    global_attributes: frozenset[tuple[str, str]]
    """(global name, attribute) pairs for attributes loaded directly from a global, e.g. ('Helper', 'build')."""
    nested: tuple[types.CodeType, ...]
    """Code objects nested in the code (inner functions, lambdas, comprehensions)."""


# Facts per live code object, keyed by id() so a lookup does not hash the code object.
# The weak reference drops the entry when the code object is freed, and tells a reused id apart.
_CODE_FACTS: dict[int, tuple[weakref.ref[types.CodeType], _CodeFacts]] = {}


def _code_facts(code: types.CodeType) -> _CodeFacts:
    """Return the facts of *code*, disassembling it only the first time it is seen.

    The facts depend on nothing but the code object, which is immutable, so they
    stay valid for as long as it lives. What the names in the code are bound to
    can change between tests and is looked up again on every scan.
    """
    key = id(code)
    entry = _CODE_FACTS.get(key)
    if entry is not None and entry[0]() is code:
        return entry[1]
    facts = _read_code(code)
    _CODE_FACTS[key] = (weakref.ref(code, functools.partial(_forget_code, key)), facts)
    return facts


def _forget_code(key: int, reference: weakref.ref[types.CodeType]) -> None:
    """Drop the cached facts of a freed code object, unless its id already holds a newer entry."""
    entry = _CODE_FACTS.get(key)
    if entry is not None and entry[0] is reference:
        del _CODE_FACTS[key]


def _read_code(code: types.CodeType) -> _CodeFacts:
    """Disassemble *code* once and collect everything the scan reads from it."""
    instructions = list(dis.get_instructions(code))
    packages: set[str] = set()
    called_imports: set[str] = set()
    global_names: set[str] = set()
    local_attributes: set[tuple[str, str]] = set()
    global_attributes: set[tuple[str, str]] = set()
    for index, instruction in enumerate(instructions):
        opname = instruction.opname
        if opname == 'IMPORT_NAME':
            # The import level is the constant pushed two instructions earlier;
            # level > 0 means a relative import, which never names an installed package.
            level = instructions[index - 2].argval if index >= 2 else 0  # noqa: PLR2004
            if level == 0:
                packages.add(_top_level_package(str(instruction.argval)))
        elif opname in _GLOBAL_LOADS:
            global_names.add(str(instruction.argval))
        if opname in _ATTRIBUTE_LOADS and index:
            local = _loaded_local(instructions[index - 1])
            if local is not None:
                local_attributes.add((local, str(instruction.argval)))
            elif instructions[index - 1].opname in _GLOBAL_LOADS:
                global_attributes.add((str(instructions[index - 1].argval), str(instruction.argval)))
        if opname in _CALLABLE_LOADS and instruction.argval in _IMPORT_FUNCTIONS:
            module_name = _literal_first_argument(instructions, index + 1)
            if module_name is not None:
                called_imports.add(module_name)
    return _CodeFacts(
        packages=frozenset(packages & EXTERNAL_SYSTEM_PACKAGES),
        called_imports=frozenset(
            name for name in called_imports if _top_level_package(name) in EXTERNAL_SYSTEM_PACKAGES
        ),
        global_names=frozenset(global_names),
        local_attributes=frozenset(local_attributes),
        global_attributes=frozenset(global_attributes),
        nested=tuple(const for const in code.co_consts if isinstance(const, types.CodeType)),
    )


def _loaded_local(instruction: dis.Instruction) -> str | None:
    """Return the local *instruction* pushes last, if it loads a local (e.g. ``self``)."""
    loaded = instruction.argval
    if instruction.opname in _PAIRED_LOCAL_LOADS and isinstance(loaded, tuple):
        loaded = loaded[-1]
    if instruction.opname in _SINGLE_LOCAL_LOADS | _PAIRED_LOCAL_LOADS and isinstance(loaded, str):
        return loaded
    return None


def _literal_first_argument(instructions: list[dis.Instruction], start: int) -> str | None:
    """Return the string constant loaded next from *start* on, skipping call set-up, if the next load is one.

    Called right after an import function is loaded, this is the literal module
    name in ``pytest.importorskip('docker')`` or ``importlib.import_module(name='docker')``.
    A relative name (``'.docker'``) has the top-level package '', which matches nothing.
    In an assertion pytest has rewritten, each operand is first stored in an
    ``@py_assert`` temporary, so those stores are skipped as well.
    """
    loads = (
        instruction
        for instruction in itertools.islice(instructions, start, None)
        if instruction.opname not in _CALL_PREAMBLE and not _stores_assertion_temporary(instruction)
    )
    instruction = next(loads, None)
    if instruction is not None and _first_loaded_local(instruction).startswith('@py_assert'):
        # `assert import_module('docker')`: the rewriter stored the argument before the function was loaded
        instruction = _constant_stored_in(instructions, start, _first_loaded_local(instruction))
    if instruction is not None and instruction.opname == 'LOAD_CONST' and isinstance(instruction.argval, str):
        return instruction.argval
    return None


def _first_loaded_local(instruction: dis.Instruction) -> str:
    """Return the local *instruction* pushes first, or '' if it does not load a local."""
    loaded = instruction.argval
    if instruction.opname in _PAIRED_LOCAL_LOADS and isinstance(loaded, tuple):
        loaded = loaded[0]
    if instruction.opname in _SINGLE_LOCAL_LOADS | _PAIRED_LOCAL_LOADS and isinstance(loaded, str):
        return loaded
    return ''


def _constant_stored_in(instructions: list[dis.Instruction], before: int, temporary: str) -> dis.Instruction | None:
    """Return the instruction whose value the last store to *temporary* ahead of *before* stored."""
    for index in range(before - 1, 0, -1):
        if instructions[index].opname == 'STORE_FAST' and instructions[index].argval == temporary:
            return instructions[index - 1]
    return None


def _stores_assertion_temporary(instruction: dis.Instruction) -> bool:
    """Return whether *instruction* stores one of the ``@py_assert`` locals of pytest's assertion rewriting."""
    return (
        instruction.opname == 'STORE_FAST'
        and isinstance(instruction.argval, str)
        and instruction.argval.startswith('@py_assert')
    )


def _closure_values(function: types.FunctionType) -> list[object]:
    """Return the values held in *function*'s closure cells, skipping empty cells."""
    values: list[object] = []
    for cell in function.__closure__ or ():
        try:
            values.append(cell.cell_contents)
        except ValueError:
            continue
    return values


def _packages_used_by(callables: tuple[object, ...]) -> set[str]:
    """Return the external system packages the given callables use.

    Best-effort static inspection, not complete detection. Each function's
    bytecode (including nested functions and lambdas) is scanned for imports of
    external system packages, for calls of ``importorskip``/``import_module``/
    ``__import__`` with the literal name of a loaded package, and for global names bound to
    external system modules, classes, functions or objects. The scan follows:

    - functions, classes and instances of classes defined in the same module
      as the code that references them (every method of such a class, and of
      its base classes defined in that module, is scanned);
    - functions decorated with ``functools.wraps``, ``functools.lru_cache`` or
      ``functools.cache``, and ``functools.cached_property`` getters;
    - functions held in a function's closure, wherever they are defined (pytest
      runs ``setup_method``, ``setup_class``, ``setup_module``, ``setup_function``,
      their teardowns and unittest's ``setUpClass`` through generated fixtures that
      close over them);
    - attributes the code reads from its own ``self``/``cls`` argument, such as
      ``self.helper()`` in a test class, looked up on the owning class.

    It does not follow helpers or base classes imported from other modules,
    objects passed in as arguments, attributes of other objects, decorators that
    do not set ``__wrapped__`` (such as ``functools.partial``), classes held in a
    closure, a class its own method instantiates or passes on, import functions
    called with a computed name or, inside an assertion, by a local name, or code reached through ``getattr``/``eval``.
    Library code outside the function's own module is not followed.

    Each code object is disassembled once per process (see ``_code_facts``). The
    global and attribute lookups are repeated on every call, because what those
    names are bound to can change between tests.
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
        if id(function) not in seen:
            seen.add(id(function))
            detected |= _scan_function(function, owner, pending)
    return detected


def _scan_function(
    function: types.FunctionType,
    owner: type | None,
    pending: list[tuple[types.FunctionType, type | None]],
) -> set[str]:
    """Return the external system packages one function uses directly, queueing the code it reaches."""
    detected: set[str] = set()
    code = function.__code__
    self_name = code.co_varnames[0] if owner is not None and code.co_argcount else None
    namespace = function.__globals__
    for value in _closure_values(function):
        detected |= _follow_closure_value(value, namespace, pending)
    codes = [code]
    while codes:
        facts = _code_facts(codes.pop())
        codes.extend(facts.nested)
        detected |= facts.packages
        # importorskip('testcontainers.postgres') skips the test where that module is missing: it used nothing
        detected |= {_top_level_package(name) for name in facts.called_imports if name in sys.modules}
        for name in facts.global_names:
            detected |= _follow_global(name, facts, owner, namespace, pending)
        if owner is not None and self_name is not None:
            for local, attribute in facts.local_attributes:
                if local == self_name:
                    detected |= _scan_member(inspect.getattr_static(owner, attribute, None), owner, pending)
    return detected


def _follow_global(
    name: str,
    facts: _CodeFacts,
    owner: type | None,
    namespace: dict[str, object],
    pending: list[tuple[types.FunctionType, type | None]],
) -> set[str]:
    """Follow the global *name* a method or function loads.

    ``super(Cls, self)`` and ``Cls.helper()`` name the method's own class (or a
    base of it in the same module): only what the code reads from that class is
    followed, not every method, or one test's Docker use would be reported for
    every test of the class.
    """
    value = namespace.get(name)
    if (
        owner is not None
        and isinstance(value, type)
        # not issubclass(): a TypedDict or a Protocol raises there, and the caller would drop the whole scan
        and value in owner.__mro__
        and value.__module__ == namespace.get('__name__')
    ):
        detected: set[str] = set()
        for global_name, attribute in facts.global_attributes:
            if global_name == name:
                detected |= _scan_member(inspect.getattr_static(value, attribute, None), owner, pending)
        return detected
    if name in namespace:
        return _follow_reference(value, namespace, pending)
    return set()


def _follow_reference(
    value: object,
    namespace: dict[str, object],
    pending: list[tuple[types.FunctionType, type | None]],
) -> set[str]:
    """Report the external system package *value* belongs to, or queue the same-module code behind it."""
    package = _external_package_of(value)
    if package is not None:
        return {package}
    return _follow_local(value, namespace, pending)


def _follow_closure_value(
    value: object,
    namespace: dict[str, object],
    pending: list[tuple[types.FunctionType, type | None]],
) -> set[str]:
    """Like ``_follow_reference``, but a function held in a closure is queued wherever it is defined.

    A closure holds the very function its code calls, so following it does not
    wander into unrelated library code the way following any global name would.
    A class held in a closure is not followed: a method that calls ``super()``
    closes over its own class (the ``__class__`` cell), and scanning that class
    would report one test's Docker use for every test in it.
    """
    package = _external_package_of(value)
    if package is not None:
        return {package}
    if isinstance(value, type):
        return set()
    if not isinstance(value, types.ModuleType):
        function = _as_function(value)
        if function is not None:
            pending.append((function, _owner_class(value, function)))
            return set()
    return _follow_local(value, namespace, pending)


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

    A plain or decorated function is queued as is. A class, or an instance of
    a class, defined in that module has every method queued (with the class as
    the owner of ``self``), including the methods of its base classes defined in
    that module, and class attributes bound to external system objects are
    reported. Returns the external system packages found directly.
    """
    if isinstance(value, types.ModuleType):
        return set()
    if not isinstance(value, type):
        function = _as_function(value)
        if function is not None:
            if function.__globals__ is namespace:
                pending.append((function, _owner_class(value, function)))
            return set()
        value = type(value)
    module_name = namespace.get('__name__')
    if value.__module__ != module_name:
        return set()
    detected: set[str] = set()
    for klass in value.__mro__:
        if klass.__module__ == module_name:
            for member in vars(klass).values():
                detected |= _scan_member(member, value, pending)
    return detected
