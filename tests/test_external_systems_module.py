"""Test the external systems detection adapters.

This module tests both the FakeExternalSystemsDetector (test adapter) and
ExternalSystemsDetector (production adapter) implementations.

The external systems detectors follow hexagonal architecture:
- ExternalSystemsDetectorPort is the Port (interface)
- FakeExternalSystemsDetector is a Test Adapter (test double)
- ExternalSystemsDetector is a Production Adapter (real implementation)

This follows the same pattern as the database, network, and filesystem blocker modules.

External systems detection warns when medium tests use:
- testcontainers (testcontainers-python)
- docker (docker SDK)

Per Google's test sizes, external systems are DISCOURAGED (not prohibited)
for medium tests, so we emit warnings rather than errors.
"""

from __future__ import annotations

import collections
import dis
import functools
import gc
import importlib
import json
import sys
from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING, TypedDict

import pytest
from icontract import ViolationError

from pytest_test_categories.adapters import external_systems
from pytest_test_categories.adapters.external_systems import (
    ExternalSystemsDetector,
    ExternalSystemsWarning,
)
from pytest_test_categories.adapters.fake_external_systems import FakeExternalSystemsDetector
from pytest_test_categories.ports.external_systems import EXTERNAL_SYSTEM_PACKAGES
from pytest_test_categories.ports.network import (
    BlockerState,
    EnforcementMode,
)
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

# Module-level stand-ins for code a test might run. They mirror a test module that
# imported docker/testcontainers at top level during collection (#15). None of the
# import statements below ever execute; the detector only reads their bytecode.
fake_docker = ModuleType('docker')
FakePostgresContainer = type('PostgresContainer', (), {'__module__': 'testcontainers.postgres'})
fake_container = FakePostgresContainer()


def _references_docker_module() -> object:
    return fake_docker


def _references_container_class() -> object:
    return FakePostgresContainer()


def _references_container_instance() -> object:
    return fake_container


def _imports_docker_lazily() -> None:
    import docker  # type: ignore[import-not-found,import-untyped,unused-ignore]  # noqa: F401


def _imports_testcontainers_submodule_lazily() -> None:
    import testcontainers.postgres  # type: ignore[import-not-found,import-untyped,unused-ignore]  # noqa: F401


def _imports_relative_docker() -> None:
    from .docker import from_env  # type: ignore[import-not-found]  # noqa: F401


def _calls_local_helper() -> object:
    return _references_docker_module()


def _uses_docker_in_nested_function() -> object:
    def get_client() -> object:
        return fake_docker

    return get_client()


class _LocalHarness:
    def client(self) -> object:
        return fake_docker

    @staticmethod
    def static_client() -> object:
        return fake_docker

    @classmethod
    def class_client(cls) -> object:
        return fake_docker


def _uses_local_class() -> object:
    return _LocalHarness()


def _uses_no_external_systems() -> object:
    return json.dumps({'module': ModuleType('plain').__name__, 'size': len('x')})


@functools.wraps(_references_docker_module)
def _wrapper_of_docker_user() -> object:
    return None


def _wrapper_loop() -> None:
    return None


_wrapper_loop.__wrapped__ = _wrapper_loop  # type: ignore[attr-defined]


def _wraps_builtin() -> None:
    return None


_wraps_builtin.__wrapped__ = len  # type: ignore[attr-defined]


class _DockerStack:
    def start(self) -> object:
        return fake_docker


docker_stack = _DockerStack()


class _OuterNamespace:
    class InnerTestClass:
        def helper(self) -> object:
            return fake_docker

        def it_calls_self_helper(self) -> object:
            return self.helper()


def _uses_module_level_instance() -> object:
    return docker_stack.start()


class _HarnessWithContainerAttribute:
    container_class = FakePostgresContainer


def _uses_class_with_container_attribute() -> object:
    return _HarnessWithContainerAttribute


class _TestClassWithHelpers:
    container_class = FakePostgresContainer

    def helper(self) -> object:
        return fake_docker

    @property
    def client(self) -> object:
        return fake_docker

    def it_calls_self_helper(self) -> object:
        return self.helper()

    def it_reads_self_property(self) -> object:
        return self.client

    def it_reads_self_class_attribute(self) -> object:
        return self.container_class

    def it_uses_self_inside_a_closure(self) -> object:
        def call_helper() -> object:
            return self.helper()

        return call_helper()

    def it_reads_an_attribute_of_another_object(self, other: _TestClassWithHelpers) -> object:
        return other.helper

    def it_reads_self_after_another_local(self, other: object) -> object:
        return (other, self.helper())

    @staticmethod
    def static_reading_argument_attribute(other: _TestClassWithHelpers) -> object:
        return other.helper


# Code the scan of #15 missed (#37): cached helper factories, inherited methods, closures
# (how pytest runs setup_method/setup_class) and import functions given a literal name.
@functools.lru_cache
def _lru_cached_docker_factory() -> object:
    return fake_docker


@functools.cache
def _cached_container_factory() -> object:
    return FakePostgresContainer()


def _calls_lru_cached_helper() -> object:
    return _lru_cached_docker_factory()


def _calls_cached_helper() -> object:
    return _cached_container_factory()


class _HarnessWithCachedMembers:
    @functools.cached_property
    def client(self) -> object:
        return fake_docker

    @functools.cache  # noqa: B019
    def container(self) -> object:
        return FakePostgresContainer()


def _uses_class_with_cached_members() -> object:
    return _HarnessWithCachedMembers


class _BaseStack:
    def start(self) -> object:
        return fake_docker


class _DerivedStack(_BaseStack):
    pass


derived_stack = _DerivedStack()


def _uses_inherited_method_of_module_level_instance() -> object:
    return derived_stack.start()


def _uses_inherited_method_of_local_class() -> object:
    return _DerivedStack().start()


def _closing_over(value: object) -> object:
    def fixture() -> object:
        return value() if callable(value) else value

    return fixture


class _XunitStyleTestClass:
    def setup_method(self) -> None:
        self.client = self.make_client()

    def make_client(self) -> object:
        return fake_docker


def _with_an_empty_closure_cell() -> object:
    late: object = fake_docker

    def fixture() -> object:
        return late  # noqa: F821

    del late  # empties the cell fixture closes over
    return fixture


def _imports_with_importorskip() -> None:
    pytest.importorskip('docker')


def _asserts_importorskip() -> None:
    # This module is a test module, so pytest rewrites this assert and stores each operand in a temporary first
    assert pytest.importorskip('docker') is not None


def _asserts_bare_import_module() -> None:
    # Called by a bare name, the rewritten assert stores the argument before it loads the function
    assert import_module('docker') is not None


class _CallsSuperInSetup:
    def setup_method(self) -> None:
        super().__init__()  # super() closes over the class in a hidden __class__ cell

    def uses_docker(self) -> object:
        return fake_docker


class _Payload(TypedDict):
    name: str


class _BuildsATypedDict:
    def uses_docker(self) -> object:
        return fake_docker, _Payload(name='db')


class _NamesItsOwnClass:
    def setup_method(self) -> None:
        super(_NamesItsOwnClass, self).__init__()  # noqa: UP008 - the old spelling loads the class by name

    def calls_its_static_helper(self) -> object:
        return _NamesItsOwnClass.static_helper()

    @staticmethod
    def static_helper() -> object:
        return fake_docker


def _imports_with_import_module() -> None:
    importlib.import_module('testcontainers.postgres')


def _imports_with_import_module_keyword() -> None:
    importlib.import_module(name='docker')


def _imports_with_local_import_module() -> None:
    from importlib import import_module

    import_module('docker')


def _imports_with_dunder_import() -> None:
    __import__('docker')


def _imports_with_a_relative_name() -> None:
    importlib.import_module('.docker', package='plain')


def _imports_a_computed_name(name: str) -> None:
    importlib.import_module(name)


def _mentions_docker_without_importing_it() -> object:
    return {'image': str('docker'), 'tool': 'testcontainers'}  # noqa: UP018


_SCAN_COST_SOURCE = """
def helper():
    return client

class Stack:
    def first(self):
        return helper()

    def second(self):
        return [helper() for _ in range(2)]

stack = Stack()

def test_function():
    return stack.first()
"""


def _scan_cost_namespace() -> dict[str, object]:
    """Return a fresh module namespace, so its code objects are new to the process-wide cache."""
    namespace: dict[str, object] = {'__name__': 'scan_cost_fixture', 'client': fake_docker}
    exec(compile(_SCAN_COST_SOURCE, '<scan-cost-fixture>', 'exec'), namespace)  # noqa: S102
    return namespace


def _detect(*callables: object) -> set[str]:
    detector = ExternalSystemsDetector(current_test_callables=callables)
    detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
    detected = detector.check_external_systems_detected()
    detector.deactivate()
    return detected


@pytest.mark.small
class DescribeFakeExternalSystemsDetector:
    """Tests for the FakeExternalSystemsDetector test double."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the detector initializes in INACTIVE state."""
        detector = FakeExternalSystemsDetector()

        assert detector.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        detector = FakeExternalSystemsDetector()

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert detector.state == BlockerState.ACTIVE

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.deactivate()

        assert detector.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        with pytest.raises(ViolationError, match='INACTIVE'):
            detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        detector = FakeExternalSystemsDetector()

        with pytest.raises(ViolationError, match='ACTIVE'):
            detector.deactivate()

    def it_records_activation_parameters(self) -> None:
        """Verify the detector records test size and enforcement mode."""
        detector = FakeExternalSystemsDetector()

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert detector.current_test_size == TestSize.MEDIUM
        assert detector.current_enforcement_mode == EnforcementMode.WARN

    def it_detects_simulated_testcontainers_import(self) -> None:
        """Verify simulated testcontainers import is detected."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.simulate_import('testcontainers')
        detected = detector.check_external_systems_detected()

        assert detected == {'testcontainers'}

    def it_detects_simulated_docker_import(self) -> None:
        """Verify simulated docker import is detected."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.simulate_import('docker')
        detected = detector.check_external_systems_detected()

        assert detected == {'docker'}

    def it_detects_multiple_external_packages(self) -> None:
        """Verify multiple external system imports are detected."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.simulate_import('testcontainers')
        detector.simulate_import('docker')
        detected = detector.check_external_systems_detected()

        assert detected == {'testcontainers', 'docker'}

    def it_ignores_non_external_system_imports(self) -> None:
        """Verify non-external system imports are not detected."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.simulate_import('requests')
        detector.simulate_import('json')
        detected = detector.check_external_systems_detected()

        assert detected == set()

    def it_records_warning_in_warn_mode(self) -> None:
        """Verify on_external_systems_detected records warning in WARN mode."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        assert len(detector.warnings) == 1
        assert 'testcontainers' in detector.warnings[0]
        assert 'test_module.py::test_fn' in detector.warnings[0]

    def it_records_warning_in_strict_mode(self) -> None:
        """Verify on_external_systems_detected records warning in STRICT mode.

        External systems are DISCOURAGED (not prohibited) for medium tests,
        so we always warn even in STRICT mode - never raise an error.
        """
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        assert len(detector.warnings) == 1
        assert 'testcontainers' in detector.warnings[0]

    def it_does_not_record_warning_in_off_mode(self) -> None:
        """Verify on_external_systems_detected does nothing in OFF mode."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.OFF)

        detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        assert len(detector.warnings) == 0

    def it_fails_check_when_inactive(self) -> None:
        """Verify check_external_systems_detected raises when INACTIVE."""
        detector = FakeExternalSystemsDetector()

        with pytest.raises(ViolationError, match='ACTIVE'):
            detector.check_external_systems_detected()

    def it_fails_on_detection_when_inactive(self) -> None:
        """Verify on_external_systems_detected raises when INACTIVE."""
        detector = FakeExternalSystemsDetector()

        with pytest.raises(ViolationError, match='ACTIVE'):
            detector.on_external_systems_detected({'testcontainers'}, 'test::fn')

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns detector to initial state."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        detector.simulate_import('testcontainers')
        detector.on_external_systems_detected({'testcontainers'}, 'test::fn')

        detector.reset()

        assert detector.state == BlockerState.INACTIVE
        assert detector.current_test_size is None
        assert detector.current_enforcement_mode is None
        assert len(detector.simulated_imports) == 0
        assert len(detector.warnings) == 0

    def it_resets_even_when_active(self) -> None:
        """Verify reset() works regardless of current state."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.reset()

        assert detector.state == BlockerState.INACTIVE

    def it_tracks_call_counts(self) -> None:
        """Verify the detector tracks method invocation counts."""
        detector = FakeExternalSystemsDetector()

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        detector.check_external_systems_detected()
        detector.check_external_systems_detected()
        detector.deactivate()

        assert detector.activate_count == 1
        assert detector.deactivate_count == 1
        assert detector.check_count == 2

    def it_clears_simulated_imports(self) -> None:
        """Verify clear_simulated_imports removes all simulated imports."""
        detector = FakeExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        detector.simulate_import('testcontainers')
        detector.simulate_import('docker')

        detector.clear_simulated_imports()

        assert len(detector.simulated_imports) == 0

    def it_reports_is_active_correctly(self) -> None:
        """Verify is_active property reflects state."""
        detector = FakeExternalSystemsDetector()

        assert detector.is_active is False

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        assert detector.is_active is True

        detector.deactivate()  # type: ignore[unreachable]  # mypy doesn't understand icontract @require
        assert detector.is_active is False


@pytest.mark.small
class DescribeExternalSystemsDetector:
    """Tests for the ExternalSystemsDetector production adapter."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the detector initializes in INACTIVE state."""
        detector = ExternalSystemsDetector()

        assert detector.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        detector = ExternalSystemsDetector()

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert detector.state == BlockerState.ACTIVE

        detector.deactivate()

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.deactivate()

        assert detector.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        try:
            with pytest.raises(ViolationError, match='INACTIVE'):
                detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        finally:
            detector.reset()

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        detector = ExternalSystemsDetector()

        with pytest.raises(ViolationError, match='ACTIVE'):
            detector.deactivate()

    def it_stores_activation_parameters(self) -> None:
        """Verify the detector stores test size and enforcement mode."""
        detector = ExternalSystemsDetector()

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert detector.current_test_size == TestSize.MEDIUM
        assert detector.current_enforcement_mode == EnforcementMode.WARN

        detector.deactivate()

    def it_returns_empty_set_when_no_external_systems_imported(self) -> None:
        """Verify no detection when no external systems are imported."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detected = detector.check_external_systems_detected()

        assert detected == set()

        detector.deactivate()

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns detector to initial state."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.reset()

        assert detector.state == BlockerState.INACTIVE
        assert detector.current_test_size is None
        assert detector.current_enforcement_mode is None

    def it_emits_warning_in_warn_mode(self) -> None:
        """Verify on_external_systems_detected emits warning in WARN mode."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        with pytest.warns(ExternalSystemsWarning, match='testcontainers'):
            detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        detector.deactivate()

    def it_emits_warning_in_strict_mode(self) -> None:
        """Verify on_external_systems_detected emits warning in STRICT mode.

        External systems are DISCOURAGED (not prohibited) for medium tests,
        so we always warn even in STRICT mode - never raise an error.
        """
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        with pytest.warns(ExternalSystemsWarning, match='testcontainers'):
            detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        detector.deactivate()

    def it_does_not_emit_warning_in_off_mode(self) -> None:
        """Verify on_external_systems_detected does nothing in OFF mode."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.OFF)

        # This verifies no warning is emitted
        detector.on_external_systems_detected({'testcontainers'}, 'test_module.py::test_fn')

        detector.deactivate()

    def it_reports_is_active_correctly(self) -> None:
        """Verify is_active property reflects state."""
        detector = ExternalSystemsDetector()

        assert detector.is_active is False

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        assert detector.is_active is True

        detector.deactivate()  # type: ignore[unreachable]  # mypy doesn't understand icontract @require
        assert detector.is_active is False


@pytest.mark.small
class DescribeExternalSystemPackages:
    """Tests for the EXTERNAL_SYSTEM_PACKAGES constant."""

    def it_includes_testcontainers(self) -> None:
        """Verify testcontainers is in the packages list."""
        assert 'testcontainers' in EXTERNAL_SYSTEM_PACKAGES

    def it_includes_docker(self) -> None:
        """Verify docker is in the packages list."""
        assert 'docker' in EXTERNAL_SYSTEM_PACKAGES

    def it_is_a_frozenset(self) -> None:
        """Verify the packages list is immutable."""
        assert isinstance(EXTERNAL_SYSTEM_PACKAGES, frozenset)


@pytest.mark.small
class DescribeExternalSystemsWarning:
    """Tests for the ExternalSystemsWarning class."""

    def it_is_a_user_warning(self) -> None:
        """Verify ExternalSystemsWarning is a UserWarning subclass."""
        assert issubclass(ExternalSystemsWarning, UserWarning)

    def it_can_be_raised(self) -> None:
        """Verify the warning can be raised and caught."""
        import warnings

        with pytest.warns(ExternalSystemsWarning, match='test message'):
            warnings.warn('test message', ExternalSystemsWarning, stacklevel=2)


@pytest.mark.small
class DescribeExternalSystemsDetectorModulesInspection:
    """Tests that verify sys.modules inspection behavior."""

    def it_takes_snapshot_on_activation(self) -> None:
        """Verify activation takes a snapshot of current modules."""
        detector = ExternalSystemsDetector()
        initial_modules = set(sys.modules.keys())

        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        # The snapshot is stored internally
        snapshot: set[str] = object.__getattribute__(detector, '_modules_snapshot')
        assert snapshot == initial_modules

        detector.deactivate()

    def it_clears_snapshot_on_deactivation(self) -> None:
        """Verify deactivation clears the modules snapshot."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.deactivate()

        snapshot: set[str] = object.__getattribute__(detector, '_modules_snapshot')
        assert snapshot == set()

    def it_clears_snapshot_on_reset(self) -> None:
        """Verify reset clears the modules snapshot."""
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.reset()

        snapshot: set[str] = object.__getattribute__(detector, '_modules_snapshot')
        assert snapshot == set()

    def it_detects_newly_imported_external_packages(self, mocker: object) -> None:
        """Verify detection of newly imported external system packages.

        This test simulates an import by directly manipulating sys.modules.
        """
        detector = ExternalSystemsDetector()
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        # Simulate a new import by adding to sys.modules
        # Use a unique fake module name based on testcontainers
        fake_module_name = 'testcontainers._test_fake_module'
        sys.modules[fake_module_name] = type(sys)('fake_module')

        try:
            detected = detector.check_external_systems_detected()
            # The top-level package 'testcontainers' is detected
            assert 'testcontainers' in detected
        finally:
            # Clean up
            del sys.modules[fake_module_name]
            detector.deactivate()

    def it_ignores_modules_that_were_already_imported(self) -> None:
        """Verify modules present before activation are not detected."""
        detector = ExternalSystemsDetector()

        # 'sys' is already imported, ensure it's not detected as external
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        detected = detector.check_external_systems_detected()

        assert 'sys' not in detected
        assert detected == set()

        detector.deactivate()


@pytest.mark.small
class DescribeExternalSystemsDetectorCodeInspection:
    """Regression tests for #15: detect usage, not only first import.

    Packages imported at collection time are already in sys.modules when the
    per-test snapshot is taken, so the detector also inspects the code of the
    test function and its fixtures.
    """

    @pytest.mark.parametrize(
        ('test_callable', 'expected'),
        [
            pytest.param(_references_docker_module, {'docker'}, id='global-module'),
            pytest.param(_references_container_class, {'testcontainers'}, id='global-class'),
            pytest.param(_references_container_instance, {'testcontainers'}, id='global-instance'),
            pytest.param(_imports_docker_lazily, {'docker'}, id='local-import'),
            pytest.param(_imports_testcontainers_submodule_lazily, {'testcontainers'}, id='local-submodule-import'),
            pytest.param(_calls_local_helper, {'docker'}, id='same-module-helper'),
            pytest.param(_uses_docker_in_nested_function, {'docker'}, id='nested-code'),
            pytest.param(_uses_local_class, {'docker'}, id='same-module-class'),
            pytest.param(_LocalHarness().client, {'docker'}, id='bound-method'),
            pytest.param(_wrapper_of_docker_user, {'docker'}, id='functools-wraps'),
            pytest.param(_uses_module_level_instance, {'docker'}, id='module-level-instance'),
            pytest.param(_uses_class_with_container_attribute, {'testcontainers'}, id='class-attribute'),
            pytest.param(_TestClassWithHelpers().it_calls_self_helper, {'docker'}, id='self-method'),
            pytest.param(_TestClassWithHelpers().it_reads_self_property, {'docker'}, id='self-property'),
            pytest.param(
                _TestClassWithHelpers().it_reads_self_class_attribute, {'testcontainers'}, id='self-attribute'
            ),
            pytest.param(_TestClassWithHelpers().it_uses_self_inside_a_closure, {'docker'}, id='self-in-closure'),
            pytest.param(_TestClassWithHelpers.it_calls_self_helper, {'docker'}, id='unbound-method-owner'),
            pytest.param(_OuterNamespace.InnerTestClass.it_calls_self_helper, {'docker'}, id='nested-class-owner'),
            pytest.param(_TestClassWithHelpers().it_reads_self_after_another_local, {'docker'}, id='paired-local-load'),
        ],
    )
    def it_detects_packages_used_by_the_test_code(self, test_callable: object, expected: set[str]) -> None:
        """Detection does not depend on when the package was first imported."""
        detector = ExternalSystemsDetector(current_test_callables=(test_callable,))
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detected = detector.check_external_systems_detected()

        detector.deactivate()
        assert detected == expected

    @pytest.mark.parametrize(
        'test_callable',
        [
            pytest.param(_imports_relative_docker, id='relative-import'),
            pytest.param(_uses_no_external_systems, id='no-external-systems'),
            pytest.param(_wrapper_loop, id='wrapper-loop'),
            pytest.param(_wraps_builtin, id='wraps-builtin'),
            pytest.param(len, id='non-python-callable'),
            pytest.param(_TestClassWithHelpers().it_reads_an_attribute_of_another_object, id='other-object-attribute'),
            pytest.param(_TestClassWithHelpers.static_reading_argument_attribute, id='static-method-has-no-self'),
        ],
    )
    def it_ignores_code_that_does_not_use_external_systems__control(self, test_callable: object) -> None:
        """Code inspection reports nothing for code that never touches docker/testcontainers.

        PASSES ON BASE: the old detector reports nothing for any callable, so an empty result is unchanged.
        """
        detector = ExternalSystemsDetector(current_test_callables=(test_callable,))
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detected = detector.check_external_systems_detected()

        detector.deactivate()
        assert detected == set()

    @pytest.mark.parametrize(
        ('test_callable', 'expected'),
        [
            pytest.param(_calls_lru_cached_helper, {'docker'}, id='lru-cache-helper'),
            pytest.param(_calls_cached_helper, {'testcontainers'}, id='cache-helper'),
            pytest.param(_lru_cached_docker_factory, {'docker'}, id='lru-cache-callable'),
            pytest.param(_uses_class_with_cached_members, {'docker', 'testcontainers'}, id='cached-class-members'),
            pytest.param(_uses_inherited_method_of_module_level_instance, {'docker'}, id='inherited-instance-method'),
            pytest.param(_uses_inherited_method_of_local_class, {'docker'}, id='inherited-class-method'),
            pytest.param(_closing_over(_references_docker_module), {'docker'}, id='closure-function'),
            pytest.param(_closing_over(fake_docker), {'docker'}, id='closure-value'),
            pytest.param(_closing_over(_XunitStyleTestClass.setup_method), {'docker'}, id='closure-setup-method'),
            pytest.param(_imports_with_importorskip, {'docker'}, id='importorskip'),
            pytest.param(_asserts_importorskip, {'docker'}, id='importorskip-in-rewritten-assert'),
            pytest.param(_asserts_bare_import_module, {'docker'}, id='bare-import-module-in-rewritten-assert'),
            pytest.param(_imports_with_import_module, {'testcontainers'}, id='import-module'),
            pytest.param(_imports_with_import_module_keyword, {'docker'}, id='import-module-keyword'),
            pytest.param(_imports_with_local_import_module, {'docker'}, id='local-import-module'),
            pytest.param(_imports_with_dunder_import, {'docker'}, id='dunder-import'),
        ],
    )
    def it_detects_code_the_first_code_scan_missed(
        self, monkeypatch: pytest.MonkeyPatch, test_callable: object, expected: set[str]
    ) -> None:
        """Regression tests for #37: decorated helpers, inherited methods, closures and import functions."""
        # An import function call counts only for a package that is loaded
        monkeypatch.setitem(sys.modules, 'docker', fake_docker)
        monkeypatch.setitem(sys.modules, 'testcontainers.postgres', ModuleType('testcontainers.postgres'))

        assert _detect(test_callable) == expected

    @pytest.mark.parametrize(
        'test_callable',
        [
            pytest.param(_closing_over(_uses_no_external_systems), id='closure-without-external-systems'),
            pytest.param(_with_an_empty_closure_cell(), id='empty-closure-cell'),
            pytest.param(_imports_with_a_relative_name, id='import-module-relative-name'),
            pytest.param(_imports_a_computed_name, id='import-module-computed-name'),
            pytest.param(_mentions_docker_without_importing_it, id='package-name-as-plain-string'),
            pytest.param(_CallsSuperInSetup.setup_method, id='class-cell-of-super'),
            pytest.param(_closing_over(_CallsSuperInSetup), id='closure-holding-a-class'),
        ],
    )
    def it_ignores_closures_and_strings_that_import_nothing__control(self, test_callable: object) -> None:
        """Closures and string constants are only reported when they reach or import an external system.

        PASSES ON BASE: the old scan read neither closures nor import-function arguments, so it reported nothing.
        """
        assert _detect(test_callable) == set()

    def it_ignores_an_import_call_for_a_package_that_is_not_loaded__control(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``importorskip('docker')`` without docker installed skips the test, which then used no external system.

        PASSES ON BASE: the old scan did not read import-function arguments at all.
        """
        monkeypatch.delitem(sys.modules, 'docker', raising=False)
        # the package is loaded and the submodule the call names is not: importorskip skips there too
        monkeypatch.setitem(sys.modules, 'testcontainers', ModuleType('testcontainers'))
        monkeypatch.delitem(sys.modules, 'testcontainers.postgres', raising=False)

        assert _detect(_imports_with_importorskip, _imports_with_import_module) == set()

    def it_scans_a_method_that_names_a_typed_dict__control(self) -> None:
        """A same-module ``TypedDict`` refuses ``issubclass``; asking it must not cost the test its warning.

        PASSES ON BASE: the old scan never compared a global with the method's own class.
        """
        assert _detect(_BuildsATypedDict.uses_docker) == {'docker'}

    def it_follows_only_what_a_method_reads_from_its_own_class(self) -> None:
        """``super(Cls, self)`` in a hook does not put every method of the class behind every test of it."""
        assert _detect(_NamesItsOwnClass.setup_method) == set()
        assert _detect(_NamesItsOwnClass.calls_its_static_helper) == {'docker'}

    def it_detects_packages_used_by_fixture_functions(self) -> None:
        """A fixture function using a container is reported for the test."""
        detector = ExternalSystemsDetector(
            current_test_callables=(_uses_no_external_systems, _references_container_class),
        )
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detected = detector.check_external_systems_detected()

        detector.deactivate()
        assert detected == {'testcontainers'}

    def it_detects_usage_on_every_activation(self) -> None:
        """The second test using docker is detected, not just the first one."""
        detector = ExternalSystemsDetector()
        detector.current_test_callables = (_references_docker_module,)
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        first = detector.check_external_systems_detected()
        detector.deactivate()

        detector.current_test_callables = (_references_docker_module,)
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        second = detector.check_external_systems_detected()
        detector.deactivate()

        assert first == second == {'docker'}

    def it_clears_callables_on_deactivation(self) -> None:
        """Deactivation forgets the previous test's callables."""
        detector = ExternalSystemsDetector(current_test_callables=(_references_docker_module,))
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.deactivate()

        assert detector.current_test_callables == ()

    def it_clears_callables_on_reset(self) -> None:
        """Reset forgets the previous test's callables."""
        detector = ExternalSystemsDetector(current_test_callables=(_references_docker_module,))
        detector.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        detector.reset()

        assert detector.current_test_callables == ()


@pytest.mark.small
class DescribeExternalSystemsDetectorScanCost:
    """Regression tests for #37: each code object is disassembled once, not on every medium test."""

    def it_disassembles_each_code_object_once_in_a_scan(self, mocker: MockerFixture) -> None:
        """One scan reads every reachable code object (the test, a helper and two methods) exactly once."""
        namespace = _scan_cost_namespace()
        spy = mocker.spy(dis, 'get_instructions')

        detected = _detect(namespace['test_function'])

        disassembled = collections.Counter(call.args[0] for call in spy.call_args_list)
        assert detected == {'docker'}
        assert {'test_function', 'helper', 'first', 'second'} <= {code.co_name for code in disassembled}
        assert set(disassembled.values()) == {1}

    def it_does_not_disassemble_again_for_later_tests(self, mocker: MockerFixture) -> None:
        """A second medium test running the same code reuses the cached facts."""
        namespace = _scan_cost_namespace()
        first = _detect(namespace['test_function'])
        spy = mocker.spy(dis, 'get_instructions')

        second = _detect(namespace['test_function'])

        assert first == second == {'docker'}
        assert spy.call_count == 0

    def it_looks_up_names_again_on_every_scan__control(self) -> None:
        """Only code facts are cached: a global rebound between tests changes the result.

        PASSES ON BASE: the old scan cached nothing, so it always saw the current bindings.
        """
        namespace = _scan_cost_namespace()
        before = _detect(namespace['test_function'])

        namespace['client'] = object()
        after = _detect(namespace['test_function'])

        assert before == {'docker'}
        assert after == set()

    def it_forgets_the_facts_of_freed_code(self) -> None:
        """The cache holds no strong reference, so code that goes away does not stay cached."""
        namespace = _scan_cost_namespace()
        _detect(namespace['test_function'])
        cached = set(external_systems._CODE_FACTS)
        code_ids = {id(namespace['test_function'].__code__), id(namespace['helper'].__code__)}  # type: ignore[attr-defined]

        namespace.clear()
        gc.collect()

        assert code_ids <= cached
        assert not code_ids & set(external_systems._CODE_FACTS)
