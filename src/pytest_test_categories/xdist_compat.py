"""pytest-xdist compatibility module.

This module provides utilities and hooks for pytest-xdist compatibility.
When tests are run in parallel with xdist, each worker process maintains
its own plugin state. This module handles aggregating results from workers
back to the controller for accurate reporting.

Key concepts:
- Controller: The main pytest process that coordinates workers
- Workers: Subprocesses (gw0, gw1, etc.) that execute tests
- workeroutput: Dict on worker config for passing data to controller

Hooks used:
- pytest_sessionfinish (worker): Send stats via workeroutput
- pytest_testnodedown (controller): Aggregate stats from workers
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from pytest_test_categories.suggestion import ResourceType, SuggestionCollector
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    import pytest

    from pytest_test_categories.distribution.stats import TestCounts
    from pytest_test_categories.reporting import TestSizeReport

# Environment variable set by xdist on worker processes
XDIST_WORKER_ENV = 'PYTEST_XDIST_WORKER'

# Keys for worker output data
WORKEROUTPUT_DISTRIBUTION_KEY = 'test_categories_distribution'
WORKEROUTPUT_REPORT_KEY = 'test_categories_report'
WORKEROUTPUT_SUGGESTION_KEY = 'test_categories_suggestions'

# The largest worker count kept: 2**53 is the largest int a float holds exactly, and percentages are computed in
# float, so a larger count is one no real run has and only a broken or hostile worker sends (10**400 overflows).
MAX_WORKER_TEST_COUNT = 2**53

# The longest worker duration kept, in seconds: a year. No test runs that long, so a longer one comes from a mocked or
# broken clock or a hostile worker, and up to the largest float it would fill the detailed report, the JSON report and
# the suggestion reason with a number of up to 309 digits.
MAX_WORKER_DURATION_SECONDS = 365 * 24 * 60 * 60


def is_xdist_worker() -> bool:
    """Check if current process is an xdist worker.

    Returns:
        True if running as an xdist worker, False otherwise.

    """
    return XDIST_WORKER_ENV in os.environ


def is_xdist_controller(config: pytest.Config) -> bool:
    """Check if current process is the xdist controller.

    The controller is the main pytest process when xdist is active.
    It coordinates workers but does not execute tests itself.

    Args:
        config: The pytest configuration object.

    Returns:
        True if this is the xdist controller, False otherwise.

    """
    # Check if xdist plugin is active
    if not config.pluginmanager.hasplugin('xdist'):
        return False

    # If we're not a worker and xdist is active, we're the controller
    # But only if there are workers configured (-n > 0)
    try:
        numprocesses = config.getoption('numprocesses', default=0)
        # numprocesses can be 'auto' string or int
        if numprocesses == 'auto' or (isinstance(numprocesses, int) and numprocesses > 0):
            return not is_xdist_worker()
    except (ValueError, TypeError):
        pass

    return False


def serialize_distribution_counts(counts: TestCounts) -> dict[str, int]:
    """Serialize TestCounts to a dict for worker output.

    Args:
        counts: The test counts to serialize.

    Returns:
        A dict that can be safely passed through workeroutput.

    """
    return {
        'small': counts.small,
        'medium': counts.medium,
        'large': counts.large,
        'xlarge': counts.xlarge,
    }


def _count_or_zero(value: object) -> int:
    """Return a worker's count if it is an int from 0 to MAX_WORKER_TEST_COUNT, else 0 (bool is not a count)."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_WORKER_TEST_COUNT:
        return value
    return 0


def deserialize_distribution_counts(data: object) -> dict[str, int]:
    """Deserialize distribution counts from worker output.

    The payload crosses a process boundary, so it is validated the way merge_report_data validates
    its payload: a payload that is not a dict counts as no tests, and a count that is not an int
    from 0 to MAX_WORKER_TEST_COUNT is zeroed while the valid counts next to it are kept. An
    exception here would escape the controller's pytest_testnodedown hook, TestCounts rejects
    negative counts, and a count above the bound would overflow when the terminal summary,
    validation or the JSON report converts it to a percentage.

    Args:
        data: The serialized counts dict, as produced by serialize_distribution_counts.

    Returns:
        A dict of ints from 0 to MAX_WORKER_TEST_COUNT, one per size, suitable for creating TestCounts.

    """
    if not isinstance(data, dict):
        data = {}
    return {size: _count_or_zero(data.get(size, 0)) for size in ('small', 'medium', 'large', 'xlarge')}


def serialize_report_data(report: TestSizeReport) -> dict[str, object]:
    """Serialize TestSizeReport data for worker output.

    Args:
        report: The test size report to serialize.

    Returns:
        A dict that can be safely passed through workeroutput.

    """
    # Convert defaultdict to regular dict with string keys
    sized_tests: dict[str, list[str]] = {}
    for size in TestSize:
        sized_tests[size.value] = list(report.sized_tests.get(size, []))

    return {
        'sized_tests': sized_tests,
        'unsized_tests': list(report.unsized_tests),
        'test_durations': dict(report.test_durations),
        'test_outcomes': dict(report.test_outcomes),
    }


def _merge_sized_tests(target: TestSizeReport, sized_tests: object) -> None:
    """Merge sized tests from worker data into target report."""
    if not isinstance(sized_tests, dict):
        return
    for size_str, tests in sized_tests.items():
        if not isinstance(tests, list):
            continue
        try:
            size = TestSize(size_str)
        except ValueError:
            continue
        for nodeid in tests:
            if isinstance(nodeid, str) and nodeid not in target.sized_tests[size]:
                target.sized_tests[size].append(nodeid)


def _merge_unsized_tests(target: TestSizeReport, unsized_tests: object) -> None:
    """Merge unsized tests from worker data into target report."""
    if not isinstance(unsized_tests, list):
        return
    for nodeid in unsized_tests:
        if isinstance(nodeid, str) and nodeid not in target.unsized_tests:
            target.unsized_tests.append(nodeid)


def _duration_or_none(value: object) -> float | None:
    """Return a worker's duration as a float if a real run can have it, else None.

    A real duration is a perf_counter difference: a non-negative float no longer than MAX_WORKER_DURATION_SECONDS.
    Anything else (not a number, a bool, an int too large for a float, inf, nan, a negative, a duration
    longer than a year) would be shown as a duration or crash the detailed report, the suggestions or the
    JSON report, which format or validate it as a float. -0.0 is kept as 0.0, so no report prints -0.0s.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    # The comparison is exact for an int of any size and false for nan, so no float() below can overflow.
    if not 0 <= value <= MAX_WORKER_DURATION_SECONDS:
        return None
    return float(value) + 0.0  # + 0.0 turns -0.0 into 0.0 and leaves every other value as it is


def _merge_durations(target: TestSizeReport, durations: object) -> None:
    """Merge test durations from worker data into target report, skipping any a real run cannot have."""
    if not isinstance(durations, dict):
        return
    for nodeid, value in durations.items():
        duration = _duration_or_none(value)
        if isinstance(nodeid, str) and duration is not None:
            target.test_durations[nodeid] = duration


def _merge_outcomes(target: TestSizeReport, outcomes: object) -> None:
    """Merge test outcomes from worker data into target report."""
    if not isinstance(outcomes, dict):
        return
    for nodeid, outcome in outcomes.items():
        if isinstance(nodeid, str) and isinstance(outcome, str):
            target.test_outcomes[nodeid] = outcome


def merge_report_data(
    target: TestSizeReport,
    worker_data: object,
) -> None:
    """Merge worker report data into target report.

    This modifies the target report in place, adding all tests from the worker.
    Worker data crosses a process boundary, so malformed parts are skipped, not raised: an entry
    whose node ID is not a str is skipped in every part, as merge_suggestion_data skips one.

    Args:
        target: The target report to merge into.
        worker_data: Serialized report data from a worker.

    """
    if not isinstance(worker_data, dict):
        return
    _merge_sized_tests(target, worker_data.get('sized_tests', {}))
    _merge_unsized_tests(target, worker_data.get('unsized_tests', []))
    _merge_durations(target, worker_data.get('test_durations', {}))
    _merge_outcomes(target, worker_data.get('test_outcomes', {}))


def serialize_suggestion_data(collector: SuggestionCollector) -> dict[str, object]:
    """Flatten a SuggestionCollector into primitives xdist can send over the wire.

    Only what a worker learns and the controller cannot is sent: resource observations and
    execution times. Current-size markers are deliberately NOT sent -- the controller collects
    every test itself, so it already has them, and re-sending would reintroduce the same
    double-count that the distribution path guards against explicitly.

    Args:
        collector: The worker's suggestion collector.

    Returns:
        A dict of primitives suitable for the xdist workeroutput channel.

    """
    return {
        'observations': {
            nodeid: [{'resource_type': str(o.resource_type), 'details': o.details} for o in obs]
            for nodeid, obs in collector.export_observations().items()
        },
        'execution_times': collector.export_execution_times(),
    }


def _merge_observations(collector: SuggestionCollector, observations: object) -> None:
    """Merge resource observations from worker data, skipping any malformed entry."""
    if not isinstance(observations, dict):
        return
    for nodeid, obs in observations.items():
        if not isinstance(nodeid, str) or not isinstance(obs, list):
            continue
        for o in obs:
            if not isinstance(o, dict):
                continue
            resource_type_str, details = o.get('resource_type'), o.get('details')
            if not isinstance(resource_type_str, str) or not isinstance(details, str):
                continue
            try:
                resource_type = ResourceType(resource_type_str)
            except ValueError:
                continue
            collector.record_observation(nodeid, resource_type, details)


def _merge_execution_times(collector: SuggestionCollector, execution_times: object) -> None:
    """Merge execution times from worker data, skipping any duration a real run cannot have."""
    if not isinstance(execution_times, dict):
        return
    for nodeid, value in execution_times.items():
        duration = _duration_or_none(value)
        if isinstance(nodeid, str) and duration is not None:
            collector.record_execution_time(nodeid, duration)


def merge_suggestion_data(collector: SuggestionCollector, data: object) -> None:
    """Merge one worker's serialized observations into the controller's collector.

    Additive by node ID. xdist assigns each test to exactly one worker, so no node ID appears in
    two workers' payloads and there is nothing to reconcile.

    The payload crosses a process boundary, so it is validated the way merge_report_data validates
    its payload: a malformed part is skipped and the rest is kept, because an exception here would
    escape the controller's pytest_testnodedown hook and lose the aggregation for the whole run.

    Args:
        collector: The controller's suggestion collector.
        data: One worker's payload, as produced by serialize_suggestion_data.

    """
    if not isinstance(data, dict):
        return
    _merge_observations(collector, data.get('observations'))
    _merge_execution_times(collector, data.get('execution_times'))
