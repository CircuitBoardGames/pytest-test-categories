"""Unit tests for formatting module.

This module tests the formatting utilities in isolation without pytest dependencies.
All functions are pure and testable with simple assertions.
"""

from __future__ import annotations

import pytest

from pytest_test_categories import formatting
from pytest_test_categories.distribution.config import DistributionConfig
from pytest_test_categories.distribution.stats import (
    DistributionRange,
    DistributionStats,
    TestCounts,
    TestPercentages,
)

# Counts out of 10,000 tests give percentages in steps of 0.01, the precision TestPercentages rounds to.
_SUITE = 10_000


def _bound_steps(distribution_range: DistributionRange) -> set[int]:
    """The range's bounds and target, and one step (0.01 points) either side of each bound, in hundredths."""
    bounds = (round(distribution_range.min_value * 100), round(distribution_range.max_value * 100))
    steps = {bound + offset for bound in bounds for offset in (-1, 0, 1)} | {round(distribution_range.target * 100)}
    return {step for step in steps if 0 <= step <= _SUITE}


def _boundary_counts(config: DistributionConfig) -> list[TestCounts]:
    """Suites that put two of the three ranges at or next to a bound; the third share is the remainder."""
    small_steps = _bound_steps(config.get_small_range())
    medium_steps = _bound_steps(config.get_medium_range())
    large_xlarge_steps = _bound_steps(config.get_large_xlarge_range())
    shares = (
        {(small, medium, _SUITE - small - medium) for small in small_steps for medium in medium_steps}
        | {(small, _SUITE - small - big, big) for small in small_steps for big in large_xlarge_steps}
        | {(_SUITE - medium - big, medium, big) for medium in medium_steps for big in large_xlarge_steps}
    )
    # Large/xlarge are judged as one share; split it so both sizes carry tests.
    return [
        TestCounts(small=small, medium=medium, large=big - big // 2, xlarge=big // 2)
        for small, medium, big in sorted(shares)
        if min(small, medium, big) >= 0
    ]


def _says_on_track(counts: TestCounts, config: DistributionConfig) -> bool:
    percentages = DistributionStats(counts=counts).calculate_percentages()
    return 'on track' in ' '.join(formatting.get_status_message(percentages, config))


def _validation_accepts(counts: TestCounts, config: DistributionConfig) -> bool:
    try:
        DistributionStats(counts=counts).validate_distribution(config)
    except ValueError:
        return False
    return True


@pytest.mark.small
class DescribePluralizeTest:
    """Test suite for pluralize_test function."""

    def it_returns_test_for_count_of_one(self) -> None:
        """Return singular 'test' when count is 1."""
        result = formatting.pluralize_test(1)
        assert result == 'test'

    def it_returns_tests_for_count_of_zero(self) -> None:
        """Return plural 'tests' when count is 0."""
        result = formatting.pluralize_test(0)
        assert result == 'tests'

    def it_returns_tests_for_count_of_two(self) -> None:
        """Return plural 'tests' when count is 2."""
        result = formatting.pluralize_test(2)
        assert result == 'tests'

    def it_returns_tests_for_large_count(self) -> None:
        """Return plural 'tests' when count is large."""
        result = formatting.pluralize_test(100)
        assert result == 'tests'


@pytest.mark.small
class DescribeFormatDistributionRow:
    """Test suite for format_distribution_row function."""

    def it_formats_row_with_singular_test(self) -> None:
        """Format row with singular 'test' when count is 1."""
        result = formatting.format_distribution_row('Small', 1, 5.5)
        assert result == '      Small      1 test  (5.50%)'

    def it_formats_row_with_plural_tests(self) -> None:
        """Format row with plural 'tests' when count is not 1."""
        result = formatting.format_distribution_row('Small', 10, 50.0)
        assert result == '      Small     10 tests (50.00%)'

    def it_formats_row_with_zero_tests(self) -> None:
        """Format row with plural 'tests' when count is 0."""
        result = formatting.format_distribution_row('Large', 0, 0.0)
        assert result == '      Large      0 tests (0.00%)'

    def it_formats_row_with_medium_size(self) -> None:
        """Format row for medium test size."""
        result = formatting.format_distribution_row('Medium', 5, 25.0)
        assert result == '      Medium     5 tests (25.00%)'

    def it_formats_row_with_xlarge_size(self) -> None:
        """Format row for xlarge test size."""
        result = formatting.format_distribution_row('XLarge', 2, 10.0)
        assert result == '      XLarge     2 tests (10.00%)'

    def it_formats_percentage_with_two_decimals(self) -> None:
        """Format percentage with exactly two decimal places."""
        result = formatting.format_distribution_row('Small', 7, 33.333333)
        assert '(33.33%)' in result

    def it_maintains_column_alignment(self) -> None:
        """Maintain consistent column alignment across different counts."""
        row1 = formatting.format_distribution_row('Small', 1, 5.0)
        row2 = formatting.format_distribution_row('Small', 100, 50.0)

        # Both rows should have the same structure before the count
        assert row1.startswith('      Small  ')
        assert row2.startswith('      Small  ')


@pytest.mark.small
class DescribeGetStatusMessage:
    """Test suite for get_status_message function."""

    def it_returns_success_message_for_good_distribution(self) -> None:
        """Return success message when distribution is within targets."""
        percentages = TestPercentages(small=80.0, medium=15.0, large=5.0, xlarge=0.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        assert 'Great job!' in message
        assert 'on track' in message

    def it_prioritizes_large_xlarge_warning(self) -> None:
        """Return large/xlarge warning when that percentage is too high."""
        percentages = TestPercentages(small=40.0, medium=20.0, large=30.0, xlarge=10.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        assert 'Large/XLarge tests are' in message
        assert '40%' in message  # 30 + 10 = 40
        assert 'too many complex tests' in message

    def it_returns_critical_small_warning_when_below_50_percent(self) -> None:
        """Return critical warning when small tests are below 50%."""
        percentages = TestPercentages(small=45.0, medium=50.0, large=5.0, xlarge=0.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        assert 'Small tests are only 45.00%' in message
        assert 'tests may be too complex' in message

    def it_returns_medium_warning_when_medium_too_high(self) -> None:
        """Return medium warning when medium tests exceed 20%."""
        # Need medium deviation > small deviation
        # medium_deviation = 25 - 20 = 5
        # small_deviation = 75 - 70 = 5 (equal, so medium wins due to if order)
        # Actually for medium to win, it needs to be > not >=, so let's make medium worse
        percentages = TestPercentages(small=72.0, medium=25.0, large=3.0, xlarge=0.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        assert 'Medium tests are 25.00%' in message
        assert 'test complexity is creeping up' in message

    def it_returns_moderate_small_warning_when_below_75_percent(self) -> None:
        """Return moderate warning when small tests are below 75% but above 50%."""
        # Need small deviation > 0 and large/xlarge <= 8%
        # large + xlarge = 15%, which is > 8%, so large/xlarge warning will fire first
        # Let's make large/xlarge acceptable
        percentages = TestPercentages(small=70.0, medium=15.0, large=13.0, xlarge=2.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        # Actually wait, 13+2 = 15% which is > 8%, so this will fail
        # Let me recalculate: we need large+xlarge <= 8%
        percentages = TestPercentages(small=70.0, medium=22.0, large=5.0, xlarge=3.0)
        lines = formatting.get_status_message(percentages)
        message = ' '.join(lines)

        # large+xlarge = 8%, small = 70% (deviation=5), medium = 22% (deviation=2)
        # medium_deviation < small_deviation, so small warning should fire
        assert 'Small tests are only 70.00%' in message
        assert 'tests may be too complex' in message

    def it_prioritizes_large_xlarge_over_small_issues(self) -> None:
        """Prioritize large/xlarge warning over small percentage issues."""
        # Both issues present, but large/xlarge should win
        percentages = TestPercentages(small=40.0, medium=10.0, large=40.0, xlarge=10.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        # Should show large/xlarge warning, not critical small warning
        assert 'Large/XLarge tests are' in message
        assert 'Small tests are only' not in message

    def it_prioritizes_critical_small_over_medium_issues(self) -> None:
        """Prioritize critical small warning over medium issues when large/xlarge is acceptable."""
        # Critical small (< 50%) with medium > 20% but large+xlarge <= 8%
        # small=45%, medium=49%, large+xlarge=6% (to sum to 100%)
        percentages = TestPercentages(small=45.0, medium=49.0, large=4.0, xlarge=2.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        # Should show critical small warning (prioritized over medium warning)
        assert 'Small tests are only 45.00%' in message

    def it_prioritizes_medium_over_moderate_small_issues(self) -> None:
        """Prioritize medium warning over moderate small issues when medium deviation is larger."""
        # Need medium_deviation > small_deviation
        # medium_deviation = medium - 20, small_deviation = 75 - small
        # Let's use: small=73%, medium=23%, large+xlarge=4%
        # medium_deviation = 3, small_deviation = 2, so medium wins
        percentages = TestPercentages(small=73.0, medium=23.0, large=3.0, xlarge=1.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        assert 'Medium tests are 23.00%' in message

    def it_returns_list_of_strings(self) -> None:
        """Return a list of strings suitable for line-by-line output."""
        percentages = TestPercentages(small=80.0, medium=15.0, large=5.0, xlarge=0.0)

        lines = formatting.get_status_message(percentages)

        assert isinstance(lines, list)
        assert all(isinstance(line, str) for line in lines)
        assert len(lines) > 0

    def it_handles_edge_case_at_exact_thresholds(self) -> None:
        """Return appropriate message when percentages are exactly at threshold boundaries."""
        # Exactly at the edge of acceptable range
        # small=75% is at MIN_SMALL_PCT, so small_deviation = 0
        # medium=20% is at MAX_MEDIUM_PCT, so medium_deviation = 0
        # Both deviations are 0, so should return success message
        percentages = TestPercentages(small=75.0, medium=20.0, large=5.0, xlarge=0.0)

        lines = formatting.get_status_message(percentages)

        message = ' '.join(lines)
        # Both deviations are 0, so success message
        assert 'Great job!' in message


@pytest.mark.small
class DescribeGetStatusMessageWithConfiguredTargets:
    """The status block takes its ranges and thresholds from the session's DistributionConfig.

    Ranges with targets 70/20/10 and the default tolerances: small 65-75%, medium 15-25%,
    large/xlarge 7-13%.
    """

    CONFIG = DistributionConfig(small_target=70.0, medium_target=20.0, large_target=10.0)

    def it_reports_success_for_a_distribution_on_the_configured_targets(self) -> None:
        """10% large/xlarge is over the default 8% ceiling but on the configured target."""
        percentages = TestPercentages(small=70.0, medium=20.0, large=10.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, self.CONFIG))

        assert 'Great job!' in message

    def it_names_the_configured_large_xlarge_range(self) -> None:
        """The large/xlarge warning shows the configured range, not 2-8%."""
        percentages = TestPercentages(small=50.0, medium=20.0, large=20.0, xlarge=10.0)

        message = ' '.join(formatting.get_status_message(percentages, self.CONFIG))

        assert 'Large/XLarge tests are 30% of the suite (target: 7-13%)' in message

    def it_names_the_configured_medium_range(self) -> None:
        """45% small is critical against the default 75% floor, but not 25 points under the configured 65%."""
        percentages = TestPercentages(small=45.0, medium=47.0, large=8.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, self.CONFIG))

        assert 'Medium tests are 47.00% of the suite (target: 15-25%)' in message

    def it_calls_a_share_critical_that_the_default_targets_would_not(self) -> None:
        """58% small is over the default 50% critical line, but more than 25 points under a configured 85% floor."""
        config = DistributionConfig(small_target=90.0, medium_target=5.0, large_target=5.0)
        percentages = TestPercentages(small=58.0, medium=40.0, large=2.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, config))
        default_message = ' '.join(formatting.get_status_message(percentages))

        assert message == ' '.join(
            formatting.CRITICAL_SMALL_WARNING.format(
                small=58.0, target=formatting.format_target_range(config.get_small_range())
            ).splitlines()
        )
        assert default_message != message

    def it_names_the_configured_small_range(self) -> None:
        """The small warning shows the configured range, not 75-85%."""
        percentages = TestPercentages(small=60.0, medium=28.0, large=12.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, self.CONFIG))

        assert 'Small tests are only 60.00% of the suite (target: 65-75%)' in message

    def it_applies_the_configured_tolerance(self) -> None:
        """A 10-point small tolerance widens the small range to 70-90%."""
        percentages = TestPercentages(small=72.0, medium=20.0, large=8.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, DistributionConfig(small_tolerance=10.0)))

        assert 'Great job!' in message

    def it_keeps_fractional_range_bounds(self) -> None:
        """A fractional target is not rounded away in the range it names."""
        config = DistributionConfig(small_target=72.5, medium_target=20.0, large_target=7.5)
        percentages = TestPercentages(small=60.0, medium=30.0, large=10.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, config))

        assert 'Small tests are only 60.00% of the suite (target: 67.5-77.5%)' in message

    def it_uses_the_default_ranges_without_a_config(self) -> None:
        """No config means the default 80/15/5 targets, as before.

        PASSES ON BASE: a control. A session with no configured targets must see what it saw before the change.
        """
        percentages = TestPercentages(small=70.0, medium=20.0, large=10.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages))

        assert 'Large/XLarge tests are 10% of the suite (target: 2-8%)' in message


@pytest.mark.small
class DescribeGetStatusMessageAgreesWithValidation:
    """The status block says "on track" only for a distribution validate_distribution accepts.

    It used to check only four bounds (large/xlarge over, small far under, medium over, small under),
    so it said "Great job!" for small above its maximum, medium below its minimum and large/xlarge
    below its minimum, all of which validation rejects.
    """

    @pytest.mark.parametrize(
        'config',
        [
            pytest.param(DistributionConfig(), id='default-80-15-5'),
            pytest.param(DistributionConfig(small_target=10.0, medium_target=45.0, large_target=45.0), id='10-45-45'),
            pytest.param(DistributionConfig(small_target=70.0, medium_target=20.0, large_target=10.0), id='70-20-10'),
            pytest.param(DistributionConfig(small_tolerance=10.0, large_tolerance=1.5), id='custom-tolerances'),
            pytest.param(DistributionConfig(small_target=72.5, medium_target=20.0, large_target=7.5), id='fractional'),
        ],
    )
    def it_says_on_track_exactly_where_validation_accepts(self, config: DistributionConfig) -> None:
        """Every suite at or one step either side of a range bound gets the same verdict from both."""
        cases = _boundary_counts(config)

        disagreements = [
            counts for counts in cases if _says_on_track(counts, config) != _validation_accepts(counts, config)
        ]

        assert disagreements == []
        assert any(_validation_accepts(counts, config) for counts in cases)

    def it_agrees_where_the_ranges_floor_at_0__control(self) -> None:
        """With 95/5/0 targets no added bound can be crossed, and the two still agree.

        PASSES ON BASE: a control. The medium and large/xlarge minimums are 0 and the small maximum is 100,
        so none of the three bounds the fix adds can fire; the agreement must hold there before and after.
        """
        config = DistributionConfig(small_target=95.0, medium_target=5.0, large_target=0.0)
        cases = _boundary_counts(config)

        disagreements = [
            counts for counts in cases if _says_on_track(counts, config) != _validation_accepts(counts, config)
        ]

        assert disagreements == []
        assert any(_validation_accepts(counts, config) for counts in cases)

    def it_warns_when_small_is_above_its_range(self) -> None:
        """9 small and 1 medium: 90% small is over 85%, which validation rejects."""
        percentages = DistributionStats(counts=TestCounts(small=9, medium=1)).calculate_percentages()

        message = ' '.join(formatting.get_status_message(percentages))

        assert 'Small tests are 90.00% of the suite (target: 75-85%)' in message
        assert 'on track' not in message

    def it_warns_when_medium_is_below_its_range(self) -> None:
        """5% medium is under the 10-20% range; small and large/xlarge are in range."""
        percentages = TestPercentages(small=85.0, medium=5.0, large=10.0, xlarge=0.0)

        message = ' '.join(formatting.get_status_message(percentages, DistributionConfig(large_tolerance=5.0)))

        assert 'Medium tests are only 5.00% of the suite (target: 10-20%)' in message
        assert 'on track' not in message

    def it_warns_when_large_xlarge_is_below_its_range(self) -> None:
        """1/5/4/0 against 10/45/45: 40% large/xlarge is under 42-48%, which validation rejects."""
        config = DistributionConfig(small_target=10.0, medium_target=45.0, large_target=45.0)
        percentages = DistributionStats(counts=TestCounts(small=1, medium=5, large=4)).calculate_percentages()

        message = ' '.join(formatting.get_status_message(percentages, config))

        assert 'Large/XLarge tests are only 40.00% of the suite (target: 42-48%)' in message
        assert 'on track' not in message
