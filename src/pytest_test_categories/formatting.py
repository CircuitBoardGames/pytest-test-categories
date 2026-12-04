"""Formatting utilities for test distribution reports.

This module provides pure functions for formatting test distribution
data for terminal output. All functions are testable without pytest
dependencies.

These utilities follow functional programming principles:
- Pure functions with no side effects
- Depend only on input parameters
- Return formatted strings
- Fully testable with simple assertions

Example:
    >>> pluralize_test(1)
    'test'
    >>> pluralize_test(5)
    'tests'
    >>> format_distribution_row('Small', 10, 50.0)
    '      Small      10 tests (50.00%)'

"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Final,
)

from pytest_test_categories.distribution.config import DEFAULT_DISTRIBUTION_CONFIG

if TYPE_CHECKING:
    from pytest_test_categories.distribution.config import DistributionConfig
    from pytest_test_categories.distribution.stats import (
        DistributionRange,
        TestPercentages,
    )

# Small tests this many percentage points below the small range's minimum are a severe shortfall,
# reported ahead of a medium overshoot (50% with the default 75-85% small range).
CRITICAL_SMALL_SHORTFALL_PCT: Final[float] = 25.0

# Status message templates. The {target} ranges come from the session's DistributionConfig.
LARGE_XLARGE_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Large/XLarge tests are {large_xlarge_percentage:.0f}% of the suite (target: {target})
      This indicates too many complex tests. Consider:
      • Breaking large tests into smaller focused tests
      • Moving test setup into fixtures
      • Using test parameterization for repeated scenarios
"""

CRITICAL_SMALL_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Small tests are only {small:.2f}% of the suite (target: {target})
      This indicates tests may be too complex. Consider:
      • Breaking down medium tests into smaller units
      • Testing more specific behaviors individually
      • Moving complex setup into fixtures or helpers
"""

MEDIUM_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Medium tests are {medium:.2f}% of the suite (target: {target})
      This suggests test complexity is creeping up. Consider:
      • Identifying shared setup that could be simplified
      • Looking for tests that could be split into smaller units
      • Reviewing test dependencies and fixture usage
"""

MODERATE_SMALL_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Small tests are only {small:.2f}% of the suite (target: {target})
      This indicates tests may be too complex. Consider:
      • Breaking down medium tests into smaller units
      • Testing more specific behaviors individually
      • Moving complex setup into fixtures or helpers
"""

SMALL_ABOVE_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Small tests are {small:.2f}% of the suite (target: {target})
      This suggests how components work together is under-tested. Consider:
      • Adding medium tests for integration points small tests mock out
      • Adding large tests for the most important end-to-end paths
"""

MEDIUM_BELOW_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Medium tests are only {medium:.2f}% of the suite (target: {target})
      This suggests integration between components is under-tested. Consider:
      • Testing components together against local services (database, filesystem)
      • Covering the integration points that small tests mock out
"""

LARGE_XLARGE_BELOW_WARNING: Final[str] = """\
    Status: Warning! Distribution needs improvement:
      Large/XLarge tests are only {large_xlarge_percentage:.2f}% of the suite (target: {target})
      This suggests the system is rarely tested end to end. Consider:
      • Adding end-to-end tests for the most important user journeys
      • Checking that the configured large/xlarge target is the one you want
"""

SUCCESS_MESSAGE: Final[str] = """\
    Status: Great job! Your test distribution is on track.
"""


def pluralize_test(count: int) -> str:
    """Return 'test' or 'tests' based on count.

    This is a pure function that returns the correct singular or plural
    form of 'test' based on the count value.

    Args:
        count: The number of tests.

    Returns:
        'test' if count is 1, 'tests' otherwise.

    Example:
        >>> pluralize_test(1)
        'test'
        >>> pluralize_test(0)
        'tests'
        >>> pluralize_test(5)
        'tests'

    """
    return 'test' if count == 1 else 'tests'


def format_distribution_row(size: str, count: int, percentage: float) -> str:
    """Format a single row of the distribution table.

    This is a pure function that formats a distribution row with consistent
    spacing and formatting.

    Args:
        size: The test size category name (e.g., 'Small', 'Medium').
        count: Number of tests in this category.
        percentage: Percentage of tests in this category.

    Returns:
        Formatted row string with fixed-width columns.

    Example:
        >>> format_distribution_row('Small', 10, 50.0)
        '      Small      10 tests (50.00%)'
        >>> format_distribution_row('Medium', 1, 5.5)
        '      Medium      1 test  (5.50%)'

    """
    row_format = '      {:<8} {:>3} {:<5} ({:.2f}%)'
    return row_format.format(size, count, pluralize_test(count), percentage)


def format_target_range(distribution_range: DistributionRange) -> str:
    """Format a distribution range as the status message shows it.

    Example:
        >>> from pytest_test_categories.distribution.stats import DistributionRange
        >>> format_target_range(DistributionRange(target=80.0, tolerance=5.0))
        '75-85%'
        >>> format_target_range(DistributionRange(target=72.5, tolerance=5.0))
        '67.5-77.5%'

    """
    return f'{distribution_range.min_value:g}-{distribution_range.max_value:g}%'


def get_status_message(
    percentages: TestPercentages,
    config: DistributionConfig | None = None,
) -> list[str]:
    """Get the status message based on distribution percentages.

    This is a pure function that determines which status message to display
    based on the distribution percentages. It prioritizes the most severe
    deviation from target distribution.

    The ranges and thresholds come from config, the session's DistributionConfig
    that distribution validation and the JSON report use. The priority order,
    with the default ranges in brackets, is:
    1. Large/XLarge percentage above its range (>8%)
    2. Small percentage critically low: more than CRITICAL_SMALL_SHORTFALL_PCT
       points below its range (<50%)
    3. Medium percentage above its range (>20%)
    4. Small percentage below its range (<75%)
    5. Small percentage above its range (>85%)
    6. Medium percentage below its range (<10%)
    7. Large/XLarge percentage below its range (<2%)
    8. All good (success message)

    These are the bounds validate_distribution checks, compared the same way, so the success
    message appears exactly when validation accepts the distribution.

    Args:
        percentages: The current test distribution percentages.
        config: The distribution targets and tolerances. Defaults to
            DEFAULT_DISTRIBUTION_CONFIG.

    Returns:
        List of message lines to display (suitable for join or iteration).

    Example:
        >>> from pytest_test_categories.distribution.stats import TestPercentages
        >>> percentages = TestPercentages(small=80.0, medium=15.0, large=5.0, xlarge=0.0)
        >>> lines = get_status_message(percentages)
        >>> 'Great job!' in ' '.join(lines)
        True

    """
    effective_config = DEFAULT_DISTRIBUTION_CONFIG if config is None else config
    small_range = effective_config.get_small_range()
    medium_range = effective_config.get_medium_range()
    large_xlarge_range = effective_config.get_large_xlarge_range()
    large_xlarge_percentage = percentages.large + percentages.xlarge

    # Check for most severe issues first
    if large_xlarge_percentage > large_xlarge_range.max_value:
        return LARGE_XLARGE_WARNING.format(
            large_xlarge_percentage=large_xlarge_percentage,
            target=format_target_range(large_xlarge_range),
        ).splitlines()

    # If small tests are way below target (>25 points below minimum), that's the primary issue
    if percentages.small < small_range.min_value - CRITICAL_SMALL_SHORTFALL_PCT:
        return CRITICAL_SMALL_WARNING.format(
            small=percentages.small, target=format_target_range(small_range)
        ).splitlines()

    # If medium tests are significantly over target or small tests moderately under, report the worse deviation
    small_deviation = small_range.min_value - percentages.small if percentages.small < small_range.min_value else 0
    medium_deviation = percentages.medium - medium_range.max_value if percentages.medium > medium_range.max_value else 0

    if medium_deviation > small_deviation:
        return MEDIUM_WARNING.format(medium=percentages.medium, target=format_target_range(medium_range)).splitlines()
    if small_deviation > 0:
        return MODERATE_SMALL_WARNING.format(
            small=percentages.small, target=format_target_range(small_range)
        ).splitlines()

    under_represented = _under_represented_warning(percentages, effective_config)
    if under_represented is not None:
        return under_represented.splitlines()

    return SUCCESS_MESSAGE.splitlines()


def _under_represented_warning(percentages: TestPercentages, config: DistributionConfig) -> str | None:
    """Return the warning for the bounds validation rejects that the checks above do not cover, if one is crossed.

    Small above its maximum, medium below its minimum and large/xlarge below its minimum. Without these the
    status block said "on track" for a distribution validation fails.
    """
    small_range = config.get_small_range()
    medium_range = config.get_medium_range()
    large_xlarge_range = config.get_large_xlarge_range()
    large_xlarge_percentage = percentages.large + percentages.xlarge

    if percentages.small > small_range.max_value:
        return SMALL_ABOVE_WARNING.format(small=percentages.small, target=format_target_range(small_range))
    if percentages.medium < medium_range.min_value:
        return MEDIUM_BELOW_WARNING.format(medium=percentages.medium, target=format_target_range(medium_range))
    if large_xlarge_percentage < large_xlarge_range.min_value:
        return LARGE_XLARGE_BELOW_WARNING.format(
            large_xlarge_percentage=large_xlarge_percentage, target=format_target_range(large_xlarge_range)
        )
    return None
