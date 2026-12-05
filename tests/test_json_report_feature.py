"""Integration tests for JSON report export feature.

This module tests the end-to-end JSON report export functionality
using pytester to simulate real pytest runs.
"""

from __future__ import annotations

import json

import pytest


@pytest.mark.medium
class DescribeJsonReportExport:
    """Test suite for JSON report export feature."""

    def it_generates_json_report_with_json_option(self, pytester: pytest.Pytester) -> None:
        """Generate JSON report when --test-size-report=json is specified."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small_one():
                assert True

            @pytest.mark.small
            def test_small_two():
                assert True

            @pytest.mark.medium
            def test_medium_one():
                assert True
            """
        )

        result = pytester.runpytest('--test-size-report=json')

        result.assert_outcomes(passed=3)
        output = result.stdout.str()
        assert '"version"' in output
        assert '"timestamp"' in output
        assert '"summary"' in output
        assert '"distribution"' in output

    def it_writes_json_report_to_file(self, pytester: pytest.Pytester) -> None:
        """Write JSON report to file when --test-size-report-file is specified."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True

            @pytest.mark.medium
            def test_medium():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=2)
        assert report_path.exists()
        report_content = json.loads(report_path.read_text())
        assert 'version' in report_content
        assert 'summary' in report_content
        assert report_content['summary']['total_tests'] == 2

    def it_includes_distribution_statistics_in_json(self, pytester: pytest.Pytester) -> None:
        """Include distribution statistics in JSON output."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True

            @pytest.mark.medium
            def test_medium():
                assert True

            @pytest.mark.large
            def test_large():
                assert True

            @pytest.mark.xlarge
            def test_xlarge():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=4)
        report = json.loads(report_path.read_text())
        distribution = report['summary']['distribution']

        assert distribution['small']['count'] == 1
        assert distribution['medium']['count'] == 1
        assert distribution['large']['count'] == 1
        assert distribution['xlarge']['count'] == 1

    def it_includes_per_test_details_in_json(self, pytester: pytest.Pytester) -> None:
        """Include per-test details in JSON output."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small_one():
                assert True

            @pytest.mark.medium
            def test_medium_fail():
                assert False
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=1, failed=1)
        report = json.loads(report_path.read_text())

        assert len(report['tests']) == 2
        test_names = [t['name'] for t in report['tests']]
        assert any('test_small_one' in name for name in test_names)
        assert any('test_medium_fail' in name for name in test_names)

        failed_test = next(t for t in report['tests'] if 'fail' in t['name'])
        assert failed_test['status'] == 'failed'

    def it_includes_timing_violations_in_json(self, pytester: pytest.Pytester) -> None:
        """Include timing violations in JSON output."""
        pytester.makepyfile(
            test_slow="""
            import pytest
            import time

            @pytest.mark.small
            def test_slow():
                time.sleep(1.1)  # Exceeds small test limit of 1 second
                assert True

            @pytest.mark.small
            def test_fast():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        report = json.loads(report_path.read_text())

        assert report['summary']['violations']['timing'] >= 1
        slow_test = next((t for t in report['tests'] if 'slow' in t['name']), None)
        if slow_test:
            assert 'timing' in slow_test['violations']

    def it_handles_unsized_tests_in_json(self, pytester: pytest.Pytester) -> None:
        """Handle unsized tests correctly in JSON output."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True

            def test_unsized():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=2)
        report = json.loads(report_path.read_text())

        assert report['summary']['total_tests'] == 2
        unsized_test = next((t for t in report['tests'] if 'unsized' in t['name']), None)
        assert unsized_test is not None
        assert unsized_test['size'] == 'unsized'

    def it_includes_iso_timestamp_in_json(self, pytester: pytest.Pytester) -> None:
        """Include ISO 8601 formatted timestamp in JSON output."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=1)
        report = json.loads(report_path.read_text())

        timestamp = report['timestamp']
        assert 'T' in timestamp
        assert timestamp.endswith('Z')

    def it_handles_empty_test_suite_in_json(self, pytester: pytest.Pytester) -> None:
        """Handle empty test suite gracefully in JSON output."""
        empty_dir = pytester.mkpydir('empty')

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
            str(empty_dir),
        )

        assert result.ret in [0, 5]  # 0 = success, 5 = no tests collected
        assert report_path.exists()
        report = json.loads(report_path.read_text())
        assert report['summary']['total_tests'] == 0
        assert len(report['tests']) == 0

    def it_backward_compatible_with_basic_report(self, pytester: pytest.Pytester) -> None:
        """Verify backward compatibility with basic report option."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True
            """
        )

        result = pytester.runpytest('--test-size-report=basic')

        result.assert_outcomes(passed=1)
        result.stdout.fnmatch_lines(['*Test Size Report Summary*'])

    def it_backward_compatible_with_detailed_report(self, pytester: pytest.Pytester) -> None:
        """Verify backward compatibility with detailed report option."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True
            """
        )

        result = pytester.runpytest('--test-size-report=detailed')

        result.assert_outcomes(passed=1)
        result.stdout.fnmatch_lines(['*Detailed Test Size Report*'])


@pytest.mark.medium
class DescribeJsonReportFileOption:
    """Test suite for --test-size-report-file option."""

    def it_requires_json_report_format(self, pytester: pytest.Pytester) -> None:
        """Warn when --test-size-report-file used without --test-size-report=json."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=basic',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=1)
        assert not report_path.exists()

    def it_creates_parent_directories_if_needed(self, pytester: pytest.Pytester) -> None:
        """Create parent directories for report file if they do not exist."""
        pytester.makepyfile(
            test_example="""
            import pytest

            @pytest.mark.small
            def test_small():
                assert True
            """
        )

        report_path = pytester.path / 'nested' / 'dir' / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
        )

        result.assert_outcomes(passed=1)
        assert report_path.exists()


@pytest.mark.medium
class DescribeJsonReportDistributionTargets:
    """Test suite for the distribution targets in the JSON report."""

    TEST_FILE = """
        import pytest

        @pytest.mark.small
        def test_small_one():
            assert True

        @pytest.mark.small
        def test_small_two():
            assert True

        @pytest.mark.medium
        def test_medium():
            assert True

        @pytest.mark.xlarge
        def test_xlarge():
            assert True
        """

    def it_reports_cli_configured_targets(self, pytester: pytest.Pytester) -> None:
        """Report the targets set with the --test-categories-*-target options."""
        pytester.makepyfile(test_example=self.TEST_FILE)

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest(
            '--test-size-report=json',
            f'--test-size-report-file={report_path}',
            '--test-categories-small-target=50',
            '--test-categories-medium-target=25',
            '--test-categories-large-target=25',
        )

        result.assert_outcomes(passed=4)
        distribution = json.loads(report_path.read_text())['summary']['distribution']
        assert distribution['small']['target'] == 50.0
        assert distribution['medium']['target'] == 25.0
        assert distribution['large_xlarge'] == {'count': 1, 'percentage': 25.0, 'target': 25.0}

    def it_reports_ini_configured_targets(self, pytester: pytest.Pytester) -> None:
        """Report the targets set with the test_categories_*_target ini options."""
        pytester.makepyfile(test_example=self.TEST_FILE)
        pytester.makeini(
            """
            [pytest]
            test_categories_small_target = 60
            test_categories_medium_target = 30
            test_categories_large_target = 10
            """
        )

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest('--test-size-report=json', f'--test-size-report-file={report_path}')

        result.assert_outcomes(passed=4)
        distribution = json.loads(report_path.read_text())['summary']['distribution']
        assert distribution['small']['target'] == 60.0
        assert distribution['medium']['target'] == 30.0
        assert distribution['large_xlarge']['target'] == 10.0

    def it_reports_no_fabricated_large_and_xlarge_targets(self, pytester: pytest.Pytester) -> None:
        """Report null per-size targets for large and xlarge, which share one combined target."""
        pytester.makepyfile(test_example=self.TEST_FILE)

        report_path = pytester.path / 'report.json'
        result = pytester.runpytest('--test-size-report=json', f'--test-size-report-file={report_path}')

        result.assert_outcomes(passed=4)
        distribution = json.loads(report_path.read_text())['summary']['distribution']
        assert distribution['large']['target'] is None
        assert distribution['xlarge']['target'] is None
        assert distribution['large_xlarge']['target'] == 5.0


# Tests whose outcome no call phase gives: a setup error, a skip mark, a skip in a fixture, a teardown error;
# and for contrast a teardown skip (the test still passed), a skip and a failure in the call itself, and a pass.
OUTCOMES_OUTSIDE_THE_CALL_PHASE = """
import pytest

@pytest.fixture
def broken():
    raise RuntimeError('setup failed')

@pytest.fixture
def skipping():
    pytest.skip('no service')

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError('teardown failed')

@pytest.fixture
def skipping_teardown():
    yield
    pytest.skip('cleanup unavailable')

@pytest.mark.small
def test_setup_error(broken):
    pass

@pytest.mark.small
@pytest.mark.skip(reason='not today')
def test_skip_mark():
    pass

@pytest.mark.small
def test_skip_in_fixture(skipping):
    pass

@pytest.mark.small
def test_teardown_error(broken_teardown):
    pass

@pytest.mark.small
def test_failed_with_teardown_error(broken_teardown):
    assert False

@pytest.mark.small
def test_skip_in_teardown(skipping_teardown):
    pass

@pytest.mark.small
def test_skip_in_call():
    pytest.skip('later')

@pytest.mark.small
def test_pass():
    pass
"""

# What each of those tests is reported as, by name.
EXPECTED_OUTCOMES = {
    'test_setup_error': 'error',
    'test_skip_mark': 'skipped',
    'test_skip_in_fixture': 'skipped',
    'test_teardown_error': 'error',
    'test_failed_with_teardown_error': 'failed',
    'test_skip_in_teardown': 'passed',
    'test_skip_in_call': 'skipped',
    'test_pass': 'passed',
}


@pytest.mark.medium
class DescribeOutcomesOutsideTheCallPhase:
    """A test whose setup errored or skipped, or whose teardown errored, is reported as such (#58).

    Every test was added to the size report as passed when it was collected, and only its call phase
    changed that: the JSON report said "passed" and the detailed report Pass for a test whose setup errored
    and for a skipped one (a skip in the call itself was FAIL in the detailed report).
    """

    def it_reports_each_outcome_in_json(self, pytester: pytest.Pytester) -> None:
        """Verify the JSON report's status is error, skipped or failed for each test as pytest ran it."""
        pytester.makepyfile(test_outcomes=OUTCOMES_OUTSIDE_THE_CALL_PHASE)
        report_path = pytester.path / 'report.json'

        result = pytester.runpytest('--test-size-report=json', f'--test-size-report-file={report_path}')

        # pytest counts the teardown skip as a skip beside the pass, and the teardown error beside the failure.
        result.assert_outcomes(passed=3, failed=1, skipped=4, errors=3)
        statuses = {
            name: test['status']
            for test in json.loads(report_path.read_text())['tests']
            for name in EXPECTED_OUTCOMES
            if test['name'].split('::')[-1].split(' ')[0] == name
        }
        assert statuses == EXPECTED_OUTCOMES

    def it_reports_each_outcome_in_the_detailed_report(self, pytester: pytest.Pytester) -> None:
        """Verify the detailed report shows ERROR, SKIP or FAIL for each test as pytest ran it, Pass for the pass."""
        pytester.makepyfile(test_outcomes=OUTCOMES_OUTSIDE_THE_CALL_PHASE)

        result = pytester.runpytest('--test-size-report=detailed')

        result.stdout.re_match_lines(
            [
                r'test_outcomes\.py::test_failed_with_teardown_error.* small +\d+\.\ds +FAIL$',
                r'test_outcomes\.py::test_pass.* small +\d+\.\ds +Pass$',
                r'test_outcomes\.py::test_setup_error.* small +n/a +ERROR$',
                r'test_outcomes\.py::test_skip_in_call.* small +\d+\.\ds +SKIP$',
                r'test_outcomes\.py::test_skip_in_fixture.* small +n/a +SKIP$',
                r'test_outcomes\.py::test_skip_in_teardown.* small +\d+\.\ds +Pass$',
                r'test_outcomes\.py::test_skip_mark.* small +n/a +SKIP$',
                r'test_outcomes\.py::test_teardown_error.* small +\d+\.\ds +ERROR$',
            ]
        )
