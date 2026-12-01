"""Feature tests for external systems detection in medium tests.

Per Google's test sizes table, "Use external systems" is **Discouraged** (not
prohibited) for medium tests. This feature implements a warning mechanism when
medium tests appear to use external containerized systems.

These tests verify the end-to-end behavior:
- Medium tests that import testcontainers/docker get a warning
- Medium tests with allow_external_systems=True get no warning
- Large tests get no warning (external systems are expected)
- Small tests are unaffected (they have other restrictions)

Uses pytester fixture for full pytest integration testing.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.medium


@pytest.fixture(autouse=True)
def conftest_file(pytester: pytest.Pytester) -> None:
    """Create a conftest file with the test categories plugin registered."""
    pytester.makeconftest("""
        import pytest
        from pytest_test_categories.distribution.stats import DistributionStats

        @pytest.fixture
        def distribution_stats(request):
            return request.config.distribution_stats
    """)


class DescribeMediumTestExternalSystemsWarning:
    """Tests for external systems warning in medium tests."""

    def it_warns_when_medium_test_imports_testcontainers_module(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Medium tests that import testcontainers modules get a warning."""
        # Simulate importing testcontainers by adding to sys.modules
        # Note: We don't clean up - this simulates real import behavior
        pytester.makepyfile(
            test_medium_testcontainers="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_uses_testcontainers():
                '''Simulate importing testcontainers by adding to sys.modules.'''
                # Simulate testcontainers import by adding fake module
                # Real imports stay in sys.modules - we don't clean up
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                # Test passes but should get warning
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',  # Show all warnings
        )

        result.assert_outcomes(passed=1, warnings=1)
        # Check for warning about testcontainers in output
        output = result.stdout.str()
        assert 'testcontainers' in output
        assert 'ExternalSystemsWarning' in output

    def it_warns_when_medium_test_imports_docker_module(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Medium tests that import docker SDK get a warning."""
        pytester.makepyfile(
            test_medium_docker="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_uses_docker():
                '''Simulate importing docker by adding to sys.modules.'''
                # Real imports stay in sys.modules
                if 'docker' not in sys.modules:
                    fake_docker = ModuleType('docker')
                    sys.modules['docker'] = fake_docker
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1, warnings=1)
        output = result.stdout.str()
        assert 'docker' in output
        assert 'ExternalSystemsWarning' in output

    def it_does_not_warn_when_allow_external_systems_is_true(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Medium tests with allow_external_systems=True get no warning."""
        pytester.makepyfile(
            test_medium_allowed="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium(allow_external_systems=True)
            def test_external_systems_allowed():
                '''Uses testcontainers but warning is suppressed.'''
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1)
        # Should NOT have ExternalSystemsWarning
        assert 'ExternalSystemsWarning' not in result.stdout.str()

    def it_does_not_warn_when_no_external_systems_imported(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Medium tests without external system imports get no warning."""
        pytester.makepyfile(
            test_medium_normal="""
            import pytest
            import json  # Normal import, not external system

            @pytest.mark.medium
            def test_normal_medium():
                '''Regular medium test without external systems.'''
                data = json.loads('{"key": "value"}')
                assert data['key'] == 'value'
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1)
        assert 'ExternalSystemsWarning' not in result.stdout.str()


class DescribeLargeTestExternalSystems:
    """Tests verifying large tests get no external systems warning."""

    def it_does_not_warn_for_large_tests(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Large tests can use external systems without warning."""
        pytester.makepyfile(
            test_large_external="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.large
            def test_large_with_external_systems():
                '''Large tests expect external systems - no warning needed.'''
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                if 'docker' not in sys.modules:
                    fake_docker = ModuleType('docker')
                    sys.modules['docker'] = fake_docker
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1)
        # Large tests should NOT get ExternalSystemsWarning
        assert 'ExternalSystemsWarning' not in result.stdout.str()


class DescribeEnforcementModeInteraction:
    """Tests for enforcement mode interaction with external systems detection."""

    def it_does_not_warn_when_enforcement_is_off(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """No warning when enforcement mode is OFF."""
        pytester.makepyfile(
            test_enforcement_off="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_external_with_enforcement_off():
                '''External systems import with enforcement OFF.'''
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=off',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1)
        # No warning when enforcement is off
        assert 'ExternalSystemsWarning' not in result.stdout.str()

    def it_warns_when_enforcement_is_strict(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Warning is still issued when enforcement mode is STRICT."""
        pytester.makepyfile(
            test_enforcement_strict="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_external_with_enforcement_strict():
                '''External systems import with enforcement STRICT.'''
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=strict',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1, warnings=1)
        # Warning should still be issued in strict mode (external systems is warn-only)
        output = result.stdout.str()
        assert 'testcontainers' in output
        assert 'ExternalSystemsWarning' in output


class DescribeWarningMessage:
    """Tests for the warning message content."""

    def it_includes_package_name_in_warning(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Warning message includes the detected package name."""
        pytester.makepyfile(
            test_warning_content="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_warning_message():
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1, warnings=1)
        # Warning should mention testcontainers
        output = result.stdout.str()
        assert 'testcontainers' in output

    def it_includes_remediation_suggestions(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Warning message includes remediation suggestions."""
        pytester.makepyfile(
            test_warning_remediation="""
            import pytest
            import sys
            from types import ModuleType

            @pytest.mark.medium
            def test_remediation_suggestions():
                # Real imports stay in sys.modules
                if 'testcontainers' not in sys.modules:
                    fake_tc = ModuleType('testcontainers')
                    sys.modules['testcontainers'] = fake_tc
                assert True
            """
        )

        result = pytester.runpytest(
            '-v',
            '--test-categories-enforcement=warn',
            '-W',
            'default',
        )

        result.assert_outcomes(passed=1, warnings=1)
        # Warning should mention the marker option for suppression
        output = result.stdout.str()
        assert 'allow_external_systems' in output


class DescribeExternalSystemsImportedBeforeTheTestRuns:
    """Regression tests for #15: imports that happen before the per-test snapshot.

    Test modules and conftest files are imported during collection, so their
    top-level imports of docker/testcontainers are already in sys.modules when
    each test starts. Detection must look at what the test uses, not only at
    which modules were imported for the first time while it ran.
    """

    def it_warns_when_test_module_imports_docker_at_top_level(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """A top-level 'import docker' executed at collection is still detected."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(
            test_top_level_docker="""
            import pytest
            import docker

            @pytest.mark.medium
            def test_uses_docker():
                assert docker.from_env() is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1, warnings=1)
        output = result.stdout.str()
        assert 'ExternalSystemsWarning' in output
        assert 'uses external system packages: docker' in output

    def it_warns_when_a_conftest_fixture_uses_testcontainers(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """A container fixture defined in conftest.py is detected for the tests requesting it."""
        package = pytester.mkpydir('testcontainers')
        (package / 'postgres.py').write_text('class PostgresContainer:\n    pass\n')
        pytester.makeconftest("""
            import pytest
            from testcontainers.postgres import PostgresContainer

            @pytest.fixture
            def postgres():
                return PostgresContainer()

            @pytest.fixture
            def settings():
                return {'debug': True}
        """)
        pytester.makepyfile(
            test_conftest_container="""
            import pytest

            @pytest.mark.medium
            def test_with_container(postgres):
                assert postgres is not None

            @pytest.mark.medium
            def test_without_container(settings):
                assert settings['debug']
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=2, warnings=1)
        output = result.stdout.str()
        assert "Medium test 'test_conftest_container.py::test_with_container" in output
        assert "Medium test 'test_conftest_container.py::test_without_container" not in output

    def it_warns_for_every_medium_test_that_uses_docker(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Each medium test using docker warns, not just the first one in the session."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(
            test_many_docker="""
            import pytest
            import docker

            def make_client():
                return docker.from_env()

            @pytest.mark.medium
            def test_first():
                assert make_client() is not None

            @pytest.mark.medium
            def test_second():
                import docker as sdk
                assert sdk.from_env() is not None

            @pytest.mark.medium
            def test_does_not_use_docker():
                assert True
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=3, warnings=2)
        output = result.stdout.str()
        assert "Medium test 'test_many_docker.py::test_first" in output
        assert "Medium test 'test_many_docker.py::test_second" in output
        assert "Medium test 'test_many_docker.py::test_does_not_use_docker" not in output

    def it_warns_for_fixtures_requested_with_getfixturevalue(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """A fixture requested dynamically through request.getfixturevalue() is inspected too."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makeconftest("""
            import pytest
            import docker

            @pytest.fixture
            def docker_client():
                return docker.from_env()
        """)
        pytester.makepyfile(
            test_dynamic_fixture="""
            import pytest

            @pytest.mark.medium
            def test_dynamic(request):
                assert request.getfixturevalue('docker_client') is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1, warnings=1)
        assert "Medium test 'test_dynamic_fixture.py::test_dynamic" in result.stdout.str()

    def it_warns_for_an_overriding_fixture_that_wraps_a_container_fixture(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """A module fixture that requests the conftest fixture it overrides runs (and uses) it."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makeconftest("""
            import pytest
            import docker

            @pytest.fixture
            def client():
                return docker.from_env()
        """)
        pytester.makepyfile(
            test_override_wraps="""
            import pytest

            @pytest.fixture
            def client(client):
                return client

            @pytest.mark.medium
            def test_wrapped(client):
                assert client is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1, warnings=1)
        assert "Medium test 'test_override_wraps.py::test_wrapped" in result.stdout.str()

    def it_warns_for_test_class_helpers_and_module_level_helper_instances(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """self.helper() in a test class and a module-level helper instance are followed."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(
            test_helpers="""
            import pytest
            import docker

            class Stack:
                def start(self):
                    return docker.from_env()

            stack = Stack()

            @pytest.mark.medium
            def test_module_instance():
                assert stack.start() is not None

            @pytest.mark.medium
            class TestWithHelper:
                def client(self):
                    return docker.from_env()

                def test_self_helper(self):
                    assert self.client() is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=2, warnings=2)
        output = result.stdout.str()
        assert "Medium test 'test_helpers.py::test_module_instance" in output
        assert "Medium test 'test_helpers.py::TestWithHelper::test_self_helper" in output

    def it_does_not_warn_for_an_override_that_replaces_a_container_fixture__control(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """A module fixture that replaces the conftest container fixture outright uses no container.

        PASSES ON BASE: the old detector never warned for collection-time imports at all.
        """
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makeconftest("""
            import pytest
            import docker

            @pytest.fixture
            def client():
                return docker.from_env()
        """)
        pytester.makepyfile(
            test_override_replaces="""
            import pytest

            @pytest.fixture
            def client():
                return object()

            @pytest.mark.medium
            def test_replaced(client):
                assert client is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1)
        assert 'ExternalSystemsWarning' not in result.stdout.str()

    def it_does_not_warn_for_large_tests_using_top_level_imports__control(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Large tests stay exempt even when the package was imported at collection.

        PASSES ON BASE: the old detector never warned for top-level imports, and large tests are never checked.
        """
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(
            test_large_top_level="""
            import pytest
            import docker

            @pytest.mark.large
            def test_large_uses_docker():
                assert docker.from_env() is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1)
        assert 'ExternalSystemsWarning' not in result.stdout.str()

    def it_does_not_fail_a_test_whose_module_objects_break_inspection__control(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Inspection is best-effort: an object the scan cannot examine must not fail the test.

        PASSES ON BASE: the old detector never looked at the test module's objects.
        """
        pytester.makepyfile(
            test_odd="""
            import pytest

            class Odd:
                @property
                def __class__(self):
                    raise RuntimeError('this object does not say what it is')

            odd = Odd()

            @pytest.mark.medium
            def test_uses_an_odd_global():
                assert odd is not None
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1)
        assert 'PluggyTeardownRaisedWarning' not in result.stdout.str() + result.stderr.str()

    def it_does_not_warn_for_non_python_medium_items__control(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Items without a Python test function (custom collectors) have no code to inspect.

        PASSES ON BASE: the old detector only reported fresh imports, and this item imports nothing.
        """
        pytester.makeconftest("""
            import pytest

            class CustomItem(pytest.Item):
                def runtest(self):
                    pass

                def reportinfo(self):
                    return self.path, 0, 'custom'

            class CustomFile(pytest.File):
                def collect(self):
                    item = CustomItem.from_parent(self, name='custom')
                    item.add_marker(pytest.mark.medium)
                    yield item

            def pytest_collect_file(parent, file_path):
                if file_path.suffix == '.custom':
                    return CustomFile.from_parent(parent, path=file_path)
                return None
        """)
        pytester.makefile('.custom', test_item='anything')

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1)
        assert 'ExternalSystemsWarning' not in result.stdout.str()


class DescribeExternalSystemsReachedOutsideTheTestBody:
    """Regression tests for #37: code the scan of #15 still missed.

    Each module imports docker at top level, so the package is already in
    sys.modules when the test starts and only inspecting the code the test
    runs can report it.
    """

    @pytest.mark.parametrize(
        'test_module',
        [
            pytest.param(
                """
                import functools
                import pytest
                import docker

                @functools.lru_cache
                def make_client():
                    return docker.from_env()

                @pytest.mark.medium
                def test_it():
                    assert make_client() is not None
                """,
                id='lru-cache-helper',
            ),
            pytest.param(
                """
                import functools
                import pytest
                import docker

                @functools.cache
                def make_client():
                    return docker.from_env()

                @pytest.mark.medium
                def test_it():
                    assert make_client() is not None
                """,
                id='cache-helper',
            ),
            pytest.param(
                """
                import pytest
                import docker

                class Base:
                    def start(self):
                        return docker.from_env()

                class Stack(Base):
                    pass

                stack = Stack()

                @pytest.mark.medium
                def test_it():
                    assert stack.start() is not None
                """,
                id='inherited-method',
            ),
            pytest.param(
                """
                import pytest
                import docker

                @pytest.mark.medium
                class TestIt:
                    def setup_method(self):
                        self.client = docker.from_env()

                    def test_it(self):
                        assert self.client is not None
                """,
                id='setup-method',
            ),
            pytest.param(
                """
                import pytest
                import docker

                @pytest.mark.medium
                class TestIt:
                    @classmethod
                    def setup_class(cls):
                        cls.client = docker.from_env()

                    def test_it(self):
                        assert self.client is not None
                """,
                id='setup-class',
            ),
            pytest.param(
                """
                import pytest
                import docker

                def setup_module(module):
                    module.client = docker.from_env()

                @pytest.mark.medium
                def test_it():
                    assert client is not None
                """,
                id='setup-module',
            ),
            pytest.param(
                """
                import pytest
                import docker

                def setup_function(function):
                    function.client = docker.from_env()

                @pytest.mark.medium
                def test_it():
                    assert test_it.client is not None
                """,
                id='setup-function',
            ),
            pytest.param(
                """
                import unittest
                import pytest
                import docker

                @pytest.mark.medium
                class TestIt(unittest.TestCase):
                    def setUp(self):
                        self.client = docker.from_env()

                    def test_it(self):
                        assert self.client is not None
                """,
                id='unittest-setUp',
            ),
            pytest.param(
                """
                import unittest
                import pytest
                import docker

                @pytest.mark.medium
                class TestIt(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls):
                        cls.client = docker.from_env()

                    def test_it(self):
                        assert self.client is not None
                """,
                id='unittest-setUpClass',
            ),
            pytest.param(
                """
                import pytest
                import docker

                @pytest.mark.medium
                def test_it():
                    assert pytest.importorskip('docker').from_env() is not None
                """,
                id='importorskip-already-imported',
            ),
            pytest.param(
                """
                import importlib
                import pytest
                import docker

                @pytest.mark.medium
                def test_it():
                    assert importlib.import_module('docker').from_env() is not None
                """,
                id='import-module-already-imported',
            ),
        ],
    )
    def it_warns_for_docker_reached_outside_the_test_body(
        self,
        pytester: pytest.Pytester,
        test_module: str,
    ) -> None:
        """Cached helper factories, inherited methods, xunit/unittest set-up and import functions are inspected."""
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(test_reached=test_module)

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=1, warnings=1)
        assert 'uses external system packages: docker' in result.stdout.str()

    def it_does_not_warn_for_set_up_that_uses_no_external_system__control(
        self,
        pytester: pytest.Pytester,
    ) -> None:
        """Set-up methods and unittest hooks that never touch docker add no warning.

        PASSES ON BASE: the old scan never read set-up methods, so it warned for neither test.
        """
        pytester.makepyfile(docker='def from_env():\n    return object()\n')
        pytester.makepyfile(
            test_plain_setup="""
            import unittest
            import pytest
            import docker

            def setup_module(module):
                module.ready = True

            @pytest.mark.medium
            class TestXunit:
                def setup_method(self):
                    self.value = 1

                def test_it(self):
                    assert self.value == 1

            @pytest.mark.medium
            class TestUnit(unittest.TestCase):
                def setUp(self):
                    self.value = 1

                def tearDown(self):
                    self.value = 0

                def test_it(self):
                    assert self.value == 1
            """
        )

        result = pytester.runpytest('-v', '--test-categories-enforcement=warn', '-W', 'default')

        result.assert_outcomes(passed=2)
        assert 'ExternalSystemsWarning' not in result.stdout.str()
