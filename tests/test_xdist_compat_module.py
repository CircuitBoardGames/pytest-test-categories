"""Unit tests for the xdist_compat module.

These tests verify the utility functions for pytest-xdist compatibility,
including worker detection, serialization, and data merging.
"""

from __future__ import annotations

import math
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from pytest_test_categories.distribution.stats import (
    DistributionStats,
    TestCounts,
)
from pytest_test_categories.plugin import pytest_testnodedown
from pytest_test_categories.reporting import TestSizeReport
from pytest_test_categories.suggestion import ResourceType, SuggestionCollector
from pytest_test_categories.types import (
    PluginState,
    TestSize,
)
from pytest_test_categories.xdist_compat import (
    MAX_WORKER_DURATION_SECONDS,
    WORKEROUTPUT_DISTRIBUTION_KEY,
    WORKEROUTPUT_REPORT_KEY,
    WORKEROUTPUT_SUGGESTION_KEY,
    XDIST_WORKER_ENV,
    deserialize_distribution_counts,
    is_xdist_controller,
    is_xdist_worker,
    merge_report_data,
    merge_suggestion_data,
    serialize_distribution_counts,
    serialize_report_data,
    serialize_suggestion_data,
)

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.mark.small
class DescribeXdistWorkerDetection:
    """Tests for is_xdist_worker function."""

    def it_returns_false_when_env_var_not_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns False when PYTEST_XDIST_WORKER env var is not set."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        assert is_xdist_worker() is False

    def it_returns_true_when_env_var_is_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns True when PYTEST_XDIST_WORKER env var is set."""
        monkeypatch.setenv(XDIST_WORKER_ENV, 'gw0')

        assert is_xdist_worker() is True


@pytest.mark.small
class DescribeXdistControllerDetection:
    """Tests for is_xdist_controller function."""

    def it_returns_false_when_xdist_plugin_not_loaded(self, mocker: MockerFixture) -> None:
        """Returns False when xdist plugin is not registered."""
        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = False

        assert is_xdist_controller(mock_config) is False

    def it_returns_false_when_numprocesses_is_zero(
        self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Returns False when numprocesses is 0 (xdist not active)."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.return_value = 0

        assert is_xdist_controller(mock_config) is False

    def it_returns_true_when_controller_with_workers(
        self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Returns True when xdist is active and we're not a worker."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.return_value = 2

        assert is_xdist_controller(mock_config) is True

    def it_returns_true_when_numprocesses_is_auto(self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns True when numprocesses is 'auto' and we're not a worker."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.return_value = 'auto'

        assert is_xdist_controller(mock_config) is True

    def it_returns_false_when_running_as_worker(self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns False when we're running as a worker."""
        monkeypatch.setenv(XDIST_WORKER_ENV, 'gw0')

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.return_value = 2

        assert is_xdist_controller(mock_config) is False

    def it_handles_getoption_value_error(self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns False when getoption raises ValueError."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.side_effect = ValueError('Invalid option')

        assert is_xdist_controller(mock_config) is False

    def it_handles_getoption_type_error(self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns False when getoption raises TypeError."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.side_effect = TypeError('Type error')

        assert is_xdist_controller(mock_config) is False

    def it_handles_negative_numprocesses(self, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns False when numprocesses is negative (invalid config)."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)

        mock_config = mocker.Mock()
        mock_config.pluginmanager.hasplugin.return_value = True
        mock_config.getoption.return_value = -1

        assert is_xdist_controller(mock_config) is False


@pytest.mark.small
class DescribeDistributionCountsSerialization:
    """Tests for distribution counts serialization."""

    def it_serializes_test_counts_to_dict(self) -> None:
        """Serializes TestCounts to a plain dict."""
        counts = TestCounts(small=10, medium=5, large=2, xlarge=1)

        result = serialize_distribution_counts(counts)

        assert result == {'small': 10, 'medium': 5, 'large': 2, 'xlarge': 1}

    def it_deserializes_dict_to_counts(self) -> None:
        """Deserializes dict back to counts format."""
        data = {'small': 10, 'medium': 5, 'large': 2, 'xlarge': 1}

        result = deserialize_distribution_counts(data)

        assert result == {'small': 10, 'medium': 5, 'large': 2, 'xlarge': 1}

    def it_handles_missing_keys_in_deserialization(self) -> None:
        """Deserializes dict with missing keys using defaults."""
        data = {'small': 10}

        result = deserialize_distribution_counts(data)

        assert result == {'small': 10, 'medium': 0, 'large': 0, 'xlarge': 0}


@pytest.mark.small
class DescribeDistributionCountsWithMalformedPayload:
    """A malformed worker distribution payload is zeroed, never raised into pytest_testnodedown.

    deserialize_distribution_counts used to call data.get() on whatever the worker sent and pass the
    values on to TestCounts: a payload that was not a dict raised AttributeError in the controller's
    hook, and a non-integer or negative count reached TestCounts, which coerced it or raised.
    """

    @pytest.mark.parametrize(
        'payload',
        [
            pytest.param(['not', 'a', 'dict'], id='list'),
            pytest.param('small=10', id='string'),
            pytest.param(10, id='int'),
            pytest.param(None, id='none'),
        ],
    )
    def it_zeroes_a_payload_that_is_not_a_dict(self, payload: object) -> None:
        """A non-dict payload counts as no tests instead of raising AttributeError."""
        result = deserialize_distribution_counts(payload)

        assert result == {'small': 0, 'medium': 0, 'large': 0, 'xlarge': 0}

    @pytest.mark.parametrize(
        'bad_count',
        [
            pytest.param('5', id='numeric-string'),
            pytest.param('many', id='string'),
            pytest.param(2.5, id='fractional-float'),
            pytest.param(3.0, id='integral-float'),
            pytest.param(True, id='bool'),
            pytest.param(None, id='none'),
            pytest.param([1], id='list'),
            pytest.param(-1, id='negative'),
        ],
    )
    def it_zeroes_a_count_that_is_not_a_non_negative_integer(self, bad_count: object) -> None:
        """Only the bad count is zeroed; the valid counts next to it are kept."""
        payload = {'small': 10, 'medium': bad_count, 'large': 2, 'xlarge': 1}

        result = deserialize_distribution_counts(payload)

        assert result == {'small': 10, 'medium': 0, 'large': 2, 'xlarge': 1}

    @pytest.mark.parametrize(
        'huge_count',
        [
            pytest.param(10**400, id='above-float-range'),
            pytest.param(2**53 + 1, id='just-above-bound'),
        ],
    )
    def it_zeroes_a_count_above_the_bound_no_real_run_reaches(self, huge_count: int) -> None:
        """A count above MAX_WORKER_TEST_COUNT (2**53) is zeroed; it used to overflow in calculate_percentages."""
        payload = {'small': huge_count, 'medium': 1, 'large': 2, 'xlarge': 3}

        result = deserialize_distribution_counts(payload)

        assert result == {'small': 0, 'medium': 1, 'large': 2, 'xlarge': 3}

    def it_keeps_a_count_at_the_bound(self) -> None:
        """MAX_WORKER_TEST_COUNT (2**53) itself is kept.

        PASSES ON BASE: a control. The bound must not zero a count percentages can still be computed from.
        """
        result = deserialize_distribution_counts({'small': 2**53, 'medium': 1})

        assert result == {'small': 2**53, 'medium': 1, 'large': 0, 'xlarge': 0}
        assert DistributionStats(counts=TestCounts(**result)).calculate_percentages().small == 100.0

    def it_ignores_unknown_keys(self) -> None:
        """Keys other than the four sizes are not passed on to TestCounts.

        PASSES ON BASE: a control. Unknown keys were already dropped; the new validation must not start passing them on.
        """
        result = deserialize_distribution_counts({'small': 3, 'huge': 7})

        assert result == {'small': 3, 'medium': 0, 'large': 0, 'xlarge': 0}


@pytest.mark.small
class DescribeTestnodedownWithMalformedDistributionPayload:
    """The controller hook survives a malformed distribution payload and keeps aggregating."""

    @staticmethod
    def _node(config: SimpleNamespace, distribution: object) -> SimpleNamespace:
        return SimpleNamespace(config=config, workeroutput={WORKEROUTPUT_DISTRIBUTION_KEY: distribution})

    def it_takes_the_next_worker_counts_after_a_malformed_payload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-dict payload neither raises nor blocks the next worker's valid counts."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)
        config = SimpleNamespace(_test_categories_state=PluginState(), distribution_stats=DistributionStats())

        pytest_testnodedown(self._node(config, ['not', 'a', 'dict']), None)
        pytest_testnodedown(self._node(config, {'small': 8, 'medium': 2, 'large': 0, 'xlarge': 0}), None)

        assert config.distribution_stats.counts == TestCounts(small=8, medium=2, large=0, xlarge=0)

    def it_zeroes_a_negative_count_instead_of_raising(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A negative count used to reach TestCounts and raise a ValidationError in the hook."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)
        config = SimpleNamespace(_test_categories_state=PluginState(), distribution_stats=DistributionStats())

        pytest_testnodedown(self._node(config, {'small': 8, 'medium': -3, 'large': 'x', 'xlarge': 1}), None)

        assert config.distribution_stats.counts == TestCounts(small=8, medium=0, large=0, xlarge=1)

    def it_zeroes_a_count_too_large_for_the_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A count above float range used to be stored and overflow in the summary, validation and JSON report."""
        monkeypatch.delenv(XDIST_WORKER_ENV, raising=False)
        config = SimpleNamespace(_test_categories_state=PluginState(), distribution_stats=DistributionStats())

        pytest_testnodedown(self._node(config, {'small': 10**400, 'medium': 1, 'large': 0, 'xlarge': 0}), None)

        assert config.distribution_stats.counts == TestCounts(small=0, medium=1, large=0, xlarge=0)
        assert config.distribution_stats.calculate_percentages().medium == 100.0


@pytest.mark.small
class DescribeReportDataSerialization:
    """Tests for report data serialization."""

    def it_serializes_empty_report(self) -> None:
        """Serializes an empty TestSizeReport."""
        report = TestSizeReport()

        result = serialize_report_data(report)

        assert result['sized_tests'] == {
            'small': [],
            'medium': [],
            'large': [],
            'xlarge': [],
        }
        assert result['unsized_tests'] == []
        assert result['test_durations'] == {}
        assert result['test_outcomes'] == {}

    def it_serializes_report_with_tests(self) -> None:
        """Serializes a TestSizeReport with test data."""
        report = TestSizeReport()
        report.add_test('test_one', TestSize.SMALL, duration=0.1, outcome='passed')
        report.add_test('test_two', TestSize.MEDIUM, duration=0.5, outcome='failed')

        result = serialize_report_data(report)

        sized_tests = result['sized_tests']
        assert isinstance(sized_tests, dict)
        assert 'test_one' in sized_tests['small']
        assert 'test_two' in sized_tests['medium']

        test_durations = result['test_durations']
        assert isinstance(test_durations, dict)
        assert test_durations['test_one'] == 0.1

        test_outcomes = result['test_outcomes']
        assert isinstance(test_outcomes, dict)
        assert test_outcomes['test_one'] == 'passed'
        assert test_outcomes['test_two'] == 'failed'


@pytest.mark.small
class DescribeReportDataMerging:
    """Tests for report data merging."""

    def it_merges_sized_tests_from_worker(self) -> None:
        """Merges sized tests from worker data into target report."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {'small': ['test_a', 'test_b'], 'medium': ['test_c']},
            'unsized_tests': [],
            'test_durations': {},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        assert 'test_a' in target.sized_tests[TestSize.SMALL]
        assert 'test_b' in target.sized_tests[TestSize.SMALL]
        assert 'test_c' in target.sized_tests[TestSize.MEDIUM]

    def it_merges_unsized_tests(self) -> None:
        """Merges unsized tests from worker data."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {},
            'unsized_tests': ['test_unmarked'],
            'test_durations': {},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        assert 'test_unmarked' in target.unsized_tests

    def it_merges_durations(self) -> None:
        """Merges test durations from worker data."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {},
            'unsized_tests': [],
            'test_durations': {'test_a': 0.5, 'test_b': 1.2},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        assert target.test_durations['test_a'] == 0.5
        assert target.test_durations['test_b'] == 1.2

    def it_merges_outcomes(self) -> None:
        """Merges test outcomes from worker data."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {},
            'unsized_tests': [],
            'test_durations': {},
            'test_outcomes': {'test_a': 'passed', 'test_b': 'failed'},
        }

        merge_report_data(target, worker_data)

        assert target.test_outcomes['test_a'] == 'passed'
        assert target.test_outcomes['test_b'] == 'failed'

    def it_avoids_duplicate_tests(self) -> None:
        """Does not add duplicate tests when merging."""
        target = TestSizeReport()
        target.add_test('test_a', TestSize.SMALL)

        worker_data: dict[str, object] = {
            'sized_tests': {'small': ['test_a', 'test_b']},
            'unsized_tests': [],
            'test_durations': {},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        # Should have test_a only once
        assert target.sized_tests[TestSize.SMALL].count('test_a') == 1
        assert 'test_b' in target.sized_tests[TestSize.SMALL]

    def it_handles_invalid_size_strings(self) -> None:
        """Ignores invalid size strings in worker data."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {'invalid_size': ['test_a'], 'small': ['test_b']},
            'unsized_tests': [],
            'test_durations': {},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        # test_a with invalid size should be skipped
        assert 'test_a' not in target.sized_tests[TestSize.SMALL]
        assert 'test_b' in target.sized_tests[TestSize.SMALL]

    def it_handles_non_list_tests_in_sized_tests(self) -> None:
        """Skips non-list values in sized_tests dict."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': {
                'small': 'not a list',
                'medium': ['test_b'],
            },
            'unsized_tests': [],
            'test_durations': {},
            'test_outcomes': {},
        }

        merge_report_data(target, worker_data)

        # small with non-list value should be skipped
        assert target.sized_tests[TestSize.SMALL] == []
        assert 'test_b' in target.sized_tests[TestSize.MEDIUM]

    def it_handles_missing_data_keys(self) -> None:
        """Handles missing keys in worker data gracefully."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {}

        merge_report_data(target, worker_data)

        # Should not raise, target should be unchanged
        assert target.get_total_tests() == 0

    def it_handles_invalid_data_types(self) -> None:
        """Handles invalid data types gracefully."""
        target = TestSizeReport()
        worker_data: dict[str, object] = {
            'sized_tests': 'not a dict',
            'unsized_tests': 123,
            'test_durations': ['not', 'a', 'dict'],
            'test_outcomes': None,
        }

        merge_report_data(target, worker_data)

        # Should not raise, target should be unchanged
        assert target.get_total_tests() == 0


@pytest.mark.small
class DescribeWorkerOutputKeys:
    """Tests for worker output key constants."""

    def it_has_distribution_key(self) -> None:
        """Has a constant for distribution data key."""
        assert WORKEROUTPUT_DISTRIBUTION_KEY == 'test_categories_distribution'

    def it_has_report_key(self) -> None:
        """Has a constant for report data key."""
        assert WORKEROUTPUT_REPORT_KEY == 'test_categories_report'

    def it_has_worker_env_var(self) -> None:
        """Has a constant for worker env var name."""
        assert XDIST_WORKER_ENV == 'PYTEST_XDIST_WORKER'


@pytest.mark.small
class DescribeSuggestionAggregation:
    """Suggestion observations must survive the trip from an xdist worker to the controller.

    Without this the --test-categories-suggest flag produces NOTHING under -n, silently: workers
    record observations the controller never receives, and there is no error to notice.
    """

    def it_uses_a_distinct_workeroutput_key(self) -> None:
        """Its key does not collide with the distribution or report keys."""
        assert WORKEROUTPUT_SUGGESTION_KEY not in {WORKEROUTPUT_DISTRIBUTION_KEY, WORKEROUTPUT_REPORT_KEY}

    def it_round_trips_observations_and_durations(self) -> None:
        """A worker's collector serializes and merges into a controller's with nothing lost."""
        worker = SuggestionCollector()
        worker.record_observation('test_api.py::test_fetch', ResourceType.NETWORK, 'connect example.com:443')
        worker.record_observation('test_api.py::test_fetch', ResourceType.FILESYSTEM, 'open /tmp/x')
        worker.record_execution_time('test_api.py::test_fetch', 2.5)

        controller = SuggestionCollector()
        merge_suggestion_data(controller, serialize_suggestion_data(worker))

        assert controller.get_execution_time('test_api.py::test_fetch') == 2.5
        merged = controller.get_observations('test_api.py::test_fetch')
        assert {o.resource_type for o in merged} == {ResourceType.NETWORK, ResourceType.FILESYSTEM}
        assert {o.details for o in merged} == {'connect example.com:443', 'open /tmp/x'}

    def it_merges_two_workers_without_collision(self) -> None:
        """Each test belongs to exactly one worker, so merges are additive by node ID."""
        first, second = SuggestionCollector(), SuggestionCollector()
        first.record_observation('test_a.py::test_one', ResourceType.NETWORK, 'a')
        first.record_execution_time('test_a.py::test_one', 1.0)
        second.record_observation('test_b.py::test_two', ResourceType.SUBPROCESS, 'b')
        second.record_execution_time('test_b.py::test_two', 2.0)

        controller = SuggestionCollector()
        merge_suggestion_data(controller, serialize_suggestion_data(first))
        merge_suggestion_data(controller, serialize_suggestion_data(second))

        assert controller.get_execution_time('test_a.py::test_one') == 1.0
        assert controller.get_execution_time('test_b.py::test_two') == 2.0
        assert controller.observation_count == 2

    def it_omits_tests_that_recorded_no_observations(self) -> None:
        """A test with only a duration does not create an empty observation list on the wire."""
        worker = SuggestionCollector()
        worker.record_execution_time('test_c.py::test_quiet', 0.01)

        payload = serialize_suggestion_data(worker)

        assert payload['observations'] == {}
        assert payload['execution_times'] == {'test_c.py::test_quiet': 0.01}

    def it_does_not_carry_current_sizes_across_the_wire(self) -> None:
        """Current sizes stay on the controller, which collects every test itself.

        Re-sending them would reintroduce the double-count the distribution path guards against.
        """
        worker = SuggestionCollector()
        worker.record_current_size('test_d.py::test_marked', TestSize.SMALL)

        assert 'current_sizes' not in serialize_suggestion_data(worker)

    def it_tolerates_an_empty_payload(self) -> None:
        """A worker that ran no tests contributes nothing rather than raising."""
        controller = SuggestionCollector()
        merge_suggestion_data(controller, {})

        assert controller.observation_count == 0


@pytest.mark.small
class DescribeSuggestionAggregationWithMalformedPayloads:
    """A malformed worker payload is skipped piece by piece, never raised into pytest_testnodedown.

    merge_report_data has always validated worker data this way. merge_suggestion_data did not, so a
    corrupt or version-skewed payload raised AttributeError, KeyError, TypeError or ValueError inside
    the controller's hook and lost the aggregation for the whole run.
    """

    @pytest.mark.parametrize(
        'payload',
        [
            pytest.param(['not', 'a', 'dict'], id='payload-not-a-dict'),
            pytest.param({'observations': ['not', 'a', 'dict']}, id='observations-not-a-dict'),
            pytest.param({'observations': {'t.py::t': 'not a list'}}, id='observation-list-not-a-list'),
            pytest.param({'observations': {'t.py::t': ['not a dict']}}, id='observation-not-a-dict'),
            pytest.param({'observations': {'t.py::t': [{'details': 'd'}]}}, id='resource-type-missing'),
            pytest.param({'observations': {'t.py::t': [{'resource_type': 'network'}]}}, id='details-missing'),
            pytest.param(
                {'observations': {'t.py::t': [{'resource_type': 'teleport', 'details': 'd'}]}},
                id='resource-type-unknown',
            ),
            pytest.param(
                {'observations': {'t.py::t': [{'resource_type': ['network'], 'details': 'd'}]}},
                id='resource-type-not-a-string',
            ),
            pytest.param(
                {'observations': {'t.py::t': [{'resource_type': 'network', 'details': 3}]}},
                id='details-not-a-string',
            ),
            pytest.param(
                {'observations': {7: [{'resource_type': 'network', 'details': 'd'}]}},
                id='nodeid-not-a-string',
            ),
            pytest.param({'execution_times': ['not', 'a', 'dict']}, id='execution-times-not-a-dict'),
            pytest.param({'execution_times': {'t.py::t': 'slow'}}, id='duration-not-numeric'),
            pytest.param({'execution_times': {7: 1.0}}, id='duration-nodeid-not-a-string'),
        ],
    )
    def it_ignores_a_malformed_payload(self, payload: object) -> None:
        """Nothing malformed reaches the controller's collector, and nothing raises."""
        controller = SuggestionCollector()

        merge_suggestion_data(controller, payload)

        assert controller.get_all_test_nodeids() == set()

    def it_keeps_the_valid_entries_next_to_malformed_ones(self) -> None:
        """One bad entry costs only that entry, as with merge_report_data."""
        controller = SuggestionCollector()
        payload: dict[str, object] = {
            'observations': {
                'test_a.py::test_one': [
                    {'resource_type': 'teleport', 'details': 'unknown type'},
                    'not a dict',
                    {'resource_type': 'network', 'details': 'connect example.com:443'},
                ],
                'test_b.py::test_two': 'not a list',
            },
            'execution_times': {'test_a.py::test_one': 2.5, 'test_b.py::test_two': 'slow'},
        }

        merge_suggestion_data(controller, payload)

        assert [(o.resource_type, o.details) for o in controller.get_observations('test_a.py::test_one')] == [
            (ResourceType.NETWORK, 'connect example.com:443'),
        ]
        assert controller.get_execution_time('test_a.py::test_one') == 2.5
        assert controller.get_all_test_nodeids() == {'test_a.py::test_one'}

    def it_generates_suggestions_after_a_non_numeric_duration(self) -> None:
        """A non-numeric duration used to be stored and then crash suggestion generation later."""
        controller = SuggestionCollector()

        merge_suggestion_data(controller, {'execution_times': {'test_a.py::test_one': 'slow'}})

        assert controller.generate_suggestions() == []


@pytest.mark.small
class DescribeReportAggregationWithMalformedPayload:
    """merge_report_data tolerates a top-level payload that is not a dict, like its parts."""

    def it_ignores_a_payload_that_is_not_a_dict(self) -> None:
        """A list payload leaves the report untouched instead of raising AttributeError."""
        target = TestSizeReport()

        merge_report_data(target, ['not', 'a', 'dict'])

        assert target.get_total_tests() == 0


# Durations a worker could send that no real run has: perf_counter differences are finite and non-negative,
# and no test runs for longer than MAX_WORKER_DURATION_SECONDS (a year).
_DURATIONS_NO_RUN_HAS = [
    pytest.param(10**400, id='int-too-large-for-a-float'),
    pytest.param(float('inf'), id='inf'),
    pytest.param(float('-inf'), id='minus-inf'),
    pytest.param(float('nan'), id='nan'),
    pytest.param(-0.5, id='negative'),
    pytest.param(True, id='bool'),
    pytest.param(sys.float_info.max, id='largest-float'),
    pytest.param(2**1023, id='int-2**1023'),
    pytest.param(10**308, id='int-10**308'),
    pytest.param(math.nextafter(MAX_WORKER_DURATION_SECONDS, math.inf), id='just-above-a-year'),
]


@pytest.mark.small
class DescribeWorkerDurationsNoRunCanHave:
    """A worker duration or execution time no real run can have is dropped like a non-numeric one.

    Both merges used to keep any int or float. The detailed report, the suggestions and the JSON
    report then raised OverflowError or ValidationError on an int too large for a float, and showed
    inf, nan or a negative duration as if a test had taken that long.
    """

    @pytest.mark.parametrize('duration', _DURATIONS_NO_RUN_HAS)
    def it_drops_the_report_duration_and_keeps_its_neighbour(self, duration: object) -> None:
        """merge_report_data stores no duration for the bad entry and the valid one beside it."""
        target = TestSizeReport()

        merge_report_data(target, {'test_durations': {'test_a': duration, 'test_b': 1.5}})

        assert target.test_durations == {'test_b': 1.5}

    @pytest.mark.parametrize('duration', _DURATIONS_NO_RUN_HAS)
    def it_drops_the_execution_time_and_keeps_its_neighbour(self, duration: object) -> None:
        """merge_suggestion_data records no execution time for the bad entry and the valid one beside it."""
        controller = SuggestionCollector()

        merge_suggestion_data(controller, {'execution_times': {'t.py::bad': duration, 't.py::good': 1.5}})

        assert controller.get_all_test_nodeids() == {'t.py::good'}
        assert controller.get_execution_time('t.py::good') == 1.5

    def it_keeps_a_zero_and_an_int_duration_as_floats(self) -> None:
        """Zero is a real duration, and an int one is kept as the float the report declares."""
        target = TestSizeReport()
        controller = SuggestionCollector()

        merge_report_data(target, {'test_durations': {'test_a': 0, 'test_b': 2}})
        merge_suggestion_data(controller, {'execution_times': {'t.py::a': 0, 't.py::b': 2}})

        assert [(v, type(v)) for v in target.test_durations.values()] == [(0.0, float), (2.0, float)]
        assert [controller.get_execution_time('t.py::a'), controller.get_execution_time('t.py::b')] == [0.0, 2.0]

    def it_keeps_a_duration_of_exactly_a_year(self) -> None:
        """The bound itself is kept: only a duration longer than a year is one no test has."""
        target = TestSizeReport()
        controller = SuggestionCollector()

        merge_report_data(target, {'test_durations': {'test_a': MAX_WORKER_DURATION_SECONDS}})
        merge_suggestion_data(controller, {'execution_times': {'t.py::a': MAX_WORKER_DURATION_SECONDS}})

        assert MAX_WORKER_DURATION_SECONDS == 365 * 24 * 60 * 60
        assert [target.test_durations['test_a'], controller.get_execution_time('t.py::a')] == [31536000.0, 31536000.0]

    def it_stores_minus_zero_as_zero(self) -> None:
        """-0.0 is kept as 0.0, so the reports do not print -0.0s or -0ms."""
        target = TestSizeReport()
        controller = SuggestionCollector()

        merge_report_data(target, {'test_durations': {'test_a': -0.0}})
        merge_suggestion_data(controller, {'execution_times': {'t.py::a': -0.0}})

        assert [str(target.test_durations['test_a']), str(controller.get_execution_time('t.py::a'))] == ['0.0', '0.0']


@pytest.mark.small
class DescribeWorkerReportNodeIdNotAStr:
    """An entry of the worker report whose node ID is not a str is skipped, as merge_suggestion_data skips one.

    A node ID is a str. merge_report_data kept any, so an int in sized_tests or unsized_tests made the
    controller's detailed report raise TypeError when it sorted them, and one in test_durations or
    test_outcomes was stored under a key no test has.
    """

    def it_skips_a_duration_whose_node_id_is_not_a_str(self) -> None:
        """Only the duration stored under a str node ID is kept."""
        target = TestSizeReport()

        merge_report_data(target, {'test_durations': {5: 1.0, ('t.py', 'test_a'): 2.0, 'test_b': 1.5}})

        assert target.test_durations == {'test_b': 1.5}

    def it_skips_an_outcome_whose_node_id_is_not_a_str(self) -> None:
        """Only the outcome stored under a str node ID is kept."""
        target = TestSizeReport()

        merge_report_data(target, {'test_outcomes': {5: 'passed', None: 'failed', 'test_b': 'passed'}})

        assert target.test_outcomes == {'test_b': 'passed'}

    def it_skips_a_sized_test_whose_node_id_is_not_a_str(self) -> None:
        """Only the str node IDs are added to the size's list."""
        target = TestSizeReport()

        merge_report_data(target, {'sized_tests': {'small': [5, 'test_b', None]}})

        assert target.sized_tests[TestSize.SMALL] == ['test_b']

    def it_skips_an_unsized_test_whose_node_id_is_not_a_str(self) -> None:
        """Only the str node IDs are added to the unsized list."""
        target = TestSizeReport()

        merge_report_data(target, {'unsized_tests': [5, 'test_b', 1.5]})

        assert target.unsized_tests == ['test_b']
