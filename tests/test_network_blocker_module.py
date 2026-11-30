"""Test the network blocker adapters.

This module tests both the FakeNetworkBlocker (test adapter) and
SocketPatchingNetworkBlocker (production adapter) implementations.

The network blockers follow hexagonal architecture:
- NetworkBlockerPort is the Port (interface)
- FakeNetworkBlocker is a Test Adapter (test double)
- SocketPatchingNetworkBlocker is a Production Adapter (real implementation)

This follows the same pattern as the timer module (TestTimer/FakeTimer/WallTimer).
"""

from __future__ import annotations

import socket
import ssl
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from icontract import ViolationError

from pytest_test_categories.adapters.fake_network import FakeNetworkBlocker
from pytest_test_categories.adapters.network import SocketPatchingNetworkBlocker
from pytest_test_categories.exceptions import NetworkAccessViolationError
from pytest_test_categories.ports.network import (
    BlockerState,
    ConnectionAttempt,
    EnforcementMode,
    is_localhost,
)
from pytest_test_categories.types import (
    NetworkMode,
    TestSize,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_mock import MockerFixture


@pytest.mark.small
class DescribeFakeNetworkBlocker:
    """Tests for the FakeNetworkBlocker test double."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the blocker initializes in INACTIVE state."""
        blocker = FakeNetworkBlocker()

        assert blocker.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        blocker = FakeNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.state == BlockerState.ACTIVE

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.deactivate()

        assert blocker.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(ViolationError, match='INACTIVE'):
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        blocker = FakeNetworkBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.deactivate()

    def it_records_activation_parameters(self) -> None:
        """Verify the blocker records test size and enforcement mode."""
        blocker = FakeNetworkBlocker()

        blocker.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert blocker.current_test_size == TestSize.MEDIUM
        assert blocker.current_enforcement_mode == EnforcementMode.WARN

    def it_blocks_all_connections_for_small_tests(self) -> None:
        """Verify small tests cannot access any network."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is False
        assert blocker.check_connection_allowed('127.0.0.1', 80) is False
        assert blocker.check_connection_allowed('api.example.com', 443) is False

    def it_allows_localhost_for_medium_tests(self) -> None:
        """Verify medium tests can access localhost only."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is True
        assert blocker.check_connection_allowed('127.0.0.1', 80) is True
        assert blocker.check_connection_allowed('::1', 443) is True
        assert blocker.check_connection_allowed('api.example.com', 443) is False

    def it_allows_all_connections_for_large_tests(self) -> None:
        """Verify large tests can access any network."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is True
        assert blocker.check_connection_allowed('api.example.com', 443) is True
        assert blocker.check_connection_allowed('external.service.io', 9000) is True

    def it_allows_all_connections_for_xlarge_tests(self) -> None:
        """Verify xlarge tests can access any network."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.XLARGE, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is True
        assert blocker.check_connection_allowed('api.example.com', 443) is True

    def it_records_connection_attempts(self) -> None:
        """Verify the blocker tracks connection attempts."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.check_connection_allowed('api.example.com', 443)
        blocker.check_connection_allowed('localhost', 8080)

        assert len(blocker.connection_attempts) == 2
        assert blocker.connection_attempts[0] == ConnectionAttempt(
            host='api.example.com',
            port=443,
            test_nodeid='',
            allowed=False,
        )
        assert blocker.connection_attempts[1] == ConnectionAttempt(
            host='localhost',
            port=8080,
            test_nodeid='',
            allowed=False,
        )

    def it_raises_on_violation_in_strict_mode(self) -> None:
        """Verify on_violation raises NetworkAccessViolationError in STRICT mode."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(NetworkAccessViolationError) as exc_info:
            blocker.on_violation('api.example.com', 443, 'test_module.py::test_fn')

        assert exc_info.value.host == 'api.example.com'
        assert exc_info.value.port == 443
        assert exc_info.value.test_size == TestSize.SMALL

    def it_records_warning_in_warn_mode(self) -> None:
        """Verify on_violation records warning in WARN mode."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)

        blocker.on_violation('api.example.com', 443, 'test_module.py::test_fn')

        assert len(blocker.warnings) == 1
        assert 'api.example.com:443' in blocker.warnings[0]

    def it_does_nothing_in_off_mode(self) -> None:
        """Verify on_violation does nothing in OFF mode."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.OFF)

        # This should not raise
        blocker.on_violation('api.example.com', 443, 'test_module.py::test_fn')

        assert len(blocker.warnings) == 0

    def it_fails_check_connection_when_inactive(self) -> None:
        """Verify check_connection_allowed raises when INACTIVE."""
        blocker = FakeNetworkBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.check_connection_allowed('localhost', 8080)

    def it_fails_on_violation_when_inactive(self) -> None:
        """Verify on_violation raises when INACTIVE."""
        blocker = FakeNetworkBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.on_violation('localhost', 8080, 'test::fn')

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns blocker to initial state."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.check_connection_allowed('api.example.com', 443)

        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE
        assert blocker.current_test_size is None
        assert blocker.current_enforcement_mode is None
        assert len(blocker.connection_attempts) == 0
        assert len(blocker.warnings) == 0

    def it_resets_even_when_active(self) -> None:
        """Verify reset() works regardless of current state."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        # reset() should work even when ACTIVE (unlike deactivate)
        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE

    def it_tracks_call_counts(self) -> None:
        """Verify the blocker tracks method invocation counts."""
        blocker = FakeNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.check_connection_allowed('host1', 80)
        blocker.check_connection_allowed('host2', 443)
        blocker.deactivate()

        assert blocker.activate_count == 1
        assert blocker.deactivate_count == 1
        assert blocker.check_count == 2


@pytest.mark.small
class DescribeSocketPatchingNetworkBlocker:
    """Tests for the SocketPatchingNetworkBlocker production adapter."""

    def it_starts_in_inactive_state(self) -> None:
        """Verify the blocker initializes in INACTIVE state."""
        blocker = SocketPatchingNetworkBlocker()

        assert blocker.state == BlockerState.INACTIVE

    def it_transitions_to_active_on_activate(self) -> None:
        """Verify activate() transitions from INACTIVE to ACTIVE."""
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.state == BlockerState.ACTIVE

        # Clean up
        blocker.deactivate()

    def it_transitions_to_inactive_on_deactivate(self) -> None:
        """Verify deactivate() transitions from ACTIVE to INACTIVE."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.deactivate()

        assert blocker.state == BlockerState.INACTIVE

    def it_fails_to_activate_when_already_active(self) -> None:
        """Verify activate() raises when already ACTIVE."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        try:
            with pytest.raises(ViolationError, match='INACTIVE'):
                blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        finally:
            blocker.reset()

    def it_fails_to_deactivate_when_inactive(self) -> None:
        """Verify deactivate() raises when already INACTIVE."""
        blocker = SocketPatchingNetworkBlocker()

        with pytest.raises(ViolationError, match='ACTIVE'):
            blocker.deactivate()

    def it_stores_activation_parameters(self) -> None:
        """Verify the blocker stores test size and enforcement mode."""
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.MEDIUM, EnforcementMode.WARN)

        assert blocker.current_test_size == TestSize.MEDIUM
        assert blocker.current_enforcement_mode == EnforcementMode.WARN

        blocker.deactivate()

    def it_blocks_all_connections_for_small_tests(self) -> None:
        """Verify small tests cannot access any network."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is False
        assert blocker.check_connection_allowed('127.0.0.1', 80) is False
        assert blocker.check_connection_allowed('api.example.com', 443) is False

        blocker.deactivate()

    def it_allows_localhost_for_medium_tests(self) -> None:
        """Verify medium tests can access localhost only."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is True
        assert blocker.check_connection_allowed('127.0.0.1', 80) is True
        assert blocker.check_connection_allowed('::1', 443) is True
        assert blocker.check_connection_allowed('api.example.com', 443) is False

        blocker.deactivate()

    def it_allows_all_connections_for_large_tests(self) -> None:
        """Verify large tests can access any network."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', 8080) is True
        assert blocker.check_connection_allowed('api.example.com', 443) is True

        blocker.deactivate()

    def it_raises_on_violation_in_strict_mode(self) -> None:
        """Verify on_violation raises NetworkAccessViolationError in STRICT mode."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        with pytest.raises(NetworkAccessViolationError) as exc_info:
            blocker.on_violation('api.example.com', 443, 'test_module.py::test_fn')

        assert exc_info.value.host == 'api.example.com'
        assert exc_info.value.port == 443

        blocker.deactivate()

    def it_resets_to_initial_state(self) -> None:
        """Verify reset() returns blocker to initial state."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        blocker.reset()

        assert blocker.state == BlockerState.INACTIVE
        assert blocker.current_test_size is None
        assert blocker.current_enforcement_mode is None

    def it_patches_socket_on_activate(self) -> None:
        """Verify socket.socket is patched when activated."""
        import socket

        original_socket = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        # The socket class should be patched
        assert socket.socket is not original_socket

        blocker.deactivate()

        # Should be restored after deactivate
        assert socket.socket is original_socket

    def it_restores_socket_on_deactivate(self) -> None:
        """Verify socket.socket is restored when deactivated."""
        import socket

        original_socket = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.deactivate()

        assert socket.socket is original_socket

    def it_restores_socket_on_reset(self) -> None:
        """Verify socket.socket is restored on reset."""
        import socket

        original_socket = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.reset()

        assert socket.socket is original_socket

    def it_restores_the_name_resolvers_on_reset(self) -> None:
        """Verify reset() puts back the resolvers activate() wrapped, as deactivate() does.

        PASSES ON BASE for the four resolvers it wrapped; the two new names were never replaced there.
        """
        resolver_names = ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'getnameinfo', 'gethostbyaddr', 'getfqdn')
        originals = {name: getattr(socket, name) for name in resolver_names}
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.reset()

        assert {name: getattr(socket, name) for name in resolver_names} == originals

    def it_leaves_another_blockers_patch_alone_on_reset_after_deactivate(self) -> None:
        """Verify reset() after deactivate() restores nothing a second time."""
        first = SocketPatchingNetworkBlocker()
        second = SocketPatchingNetworkBlocker()

        first.activate(TestSize.SMALL, EnforcementMode.STRICT)
        first.deactivate()
        try:
            second.activate(TestSize.SMALL, EnforcementMode.STRICT)
            patched = (socket.socket, socket.getaddrinfo)

            first.reset()

            assert (socket.socket, socket.getaddrinfo) == patched
        finally:
            second.reset()

    def it_keeps_a_resolver_wrapper_taken_during_activation_working_after_deactivate(self) -> None:
        """Verify a wrapper a test kept a reference to still resolves once the blocker is gone.

        The wrapper is taken over a stub, so no lookup leaves the process.

        PASSES ON BASE: the base never forgot the saved originals on deactivate(). It fails once
        they are forgotten while the wrapper still looks its original up on each call.
        """
        with _blocker_over_stub('gethostbyname', lambda host: f'resolved:{host}', TestSize.LARGE):
            kept = socket.gethostbyname

        assert kept('example.invalid') == 'resolved:example.invalid'


@contextmanager
def _blocker_over_stubs(
    stubs: dict[str, object],
    test_size: TestSize,
    enforcement_mode: EnforcementMode = EnforcementMode.STRICT,
) -> Iterator[SocketPatchingNetworkBlocker]:
    """Activate a production blocker over stubbed socket module attributes, undoing both before returning.

    The stubs go in BEFORE activation, so the blocker wraps them and no lookup leaves the process.
    Both are undone here, in the test body, and not at fixture teardown: the plugin's own blocker
    for this test deactivates when the call phase ends, and undoing anything after that would
    reinstall its wrappers on the socket module for every later test.
    """
    reals = {name: getattr(socket, name) for name in stubs}
    for name, stub in stubs.items():
        setattr(socket, name, stub)
    try:
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, enforcement_mode)
        try:
            yield blocker
        finally:
            blocker.deactivate()
    finally:
        for name, real in reals.items():
            setattr(socket, name, real)


@contextmanager
def _blocker_over_stub(resolver_name: str, stub: object, test_size: TestSize) -> Iterator[None]:
    """Activate a production blocker over one stubbed resolver: see _blocker_over_stubs."""
    with _blocker_over_stubs({resolver_name: stub}, test_size):
        yield


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerResolvers:
    """Tests for the name-resolution wrappers the production blocker installs."""

    @pytest.mark.parametrize(
        'sockaddr',
        [
            ('127.0.0.1', 80),
            ('::1', 80, 0, 0),
        ],
    )
    def it_allows_getnameinfo_on_a_loopback_sockaddr_for_medium_tests(
        self,
        mocker: MockerFixture,
        sockaddr: tuple[str, int] | tuple[str, int, int, int],
    ) -> None:
        """Verify getnameinfo checks the host inside the sockaddr, not the stringified tuple."""
        real_getnameinfo = mocker.MagicMock(return_value=('localhost', 'http'))

        with _blocker_over_stub('getnameinfo', real_getnameinfo, TestSize.MEDIUM):
            assert socket.getnameinfo(sockaddr, 0) == ('localhost', 'http')

        real_getnameinfo.assert_called_once_with(sockaddr, 0)

    def it_blocks_getnameinfo_on_an_external_sockaddr_for_medium_tests(self, mocker: MockerFixture) -> None:
        """Verify getnameinfo on a non-loopback address is a violation naming that address."""
        real_getnameinfo = mocker.MagicMock()

        with (
            _blocker_over_stub('getnameinfo', real_getnameinfo, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getnameinfo(('93.184.216.34', 80), 0)

        assert exc_info.value.host == '93.184.216.34'
        real_getnameinfo.assert_not_called()

    def it_blocks_getaddrinfo_of_an_external_host_given_by_keyword(self, mocker: MockerFixture) -> None:
        """Verify getaddrinfo(host=..., port=...) is checked as that host, not as a call that names none.

        PASSES ON BASE: the keyword was read before this change; nothing pinned it.
        """
        real_getaddrinfo = mocker.MagicMock(return_value=[])

        with (
            _blocker_over_stub('getaddrinfo', real_getaddrinfo, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getaddrinfo(host='example.com', port=80)

        assert exc_info.value.host == 'example.com'
        real_getaddrinfo.assert_not_called()

    def it_allows_getaddrinfo_with_no_host_for_medium_tests(self, mocker: MockerFixture) -> None:
        """Verify getaddrinfo(None, port), which resolves only local addresses, is not a violation."""
        real_getaddrinfo = mocker.MagicMock(return_value=[])

        with _blocker_over_stub('getaddrinfo', real_getaddrinfo, TestSize.MEDIUM):
            assert socket.getaddrinfo(None, 80, flags=socket.AI_PASSIVE) == []

        real_getaddrinfo.assert_called_once_with(None, 80, flags=socket.AI_PASSIVE)

    @pytest.mark.parametrize('resolver_name', ['getaddrinfo', 'gethostbyname', 'gethostbyname_ex'])
    def it_allows_a_bytes_localhost_for_medium_tests(self, mocker: MockerFixture, resolver_name: str) -> None:
        """Verify a bytes host is decoded before the localhost check, not stringified to "b'...'"."""
        real_resolver = mocker.MagicMock()

        with _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM):
            getattr(socket, resolver_name)(b'localhost')

        real_resolver.assert_called_once_with(b'localhost')

    @pytest.mark.parametrize(
        ('resolver_name', 'first_arg'),
        [
            ('getaddrinfo', None),
            ('getnameinfo', ('127.0.0.1', 80)),
        ],
    )
    def it_still_blocks_local_resolution_for_small_tests__control(
        self,
        mocker: MockerFixture,
        resolver_name: str,
        first_arg: object,
    ) -> None:
        """Verify small tests, which may not touch even localhost, still cannot call a resolver.

        PASSES ON BASE: small tests were blocked before too; this pins that reading the real host did not unblock them.
        """
        real_resolver = mocker.MagicMock()

        with (
            _blocker_over_stub(resolver_name, real_resolver, TestSize.SMALL),
            pytest.raises(NetworkAccessViolationError),
        ):
            getattr(socket, resolver_name)(first_arg, 0)

        real_resolver.assert_not_called()


# The real socket.getfqdn, taken at import (collection), before any blocker wraps it. It resolves
# through the socket module's gethostbyaddr, which the tests below stub, so nothing leaves the process.
REAL_GETFQDN = socket.getfqdn

# What a stubbed gethostbyaddr answers for any name: the local host, with no dotted alias.
LOCAL_HOSTBYADDR = ('localhost', [], ['127.0.0.1'])


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerReverseResolvers:
    """gethostbyaddr() and getfqdn() resolve through DNS too, so they get the same host check (#29).

    They were not among the wrapped resolvers, so a small or medium test could look up a
    non-loopback host through either without the blocker seeing it.
    """

    @pytest.mark.parametrize(
        ('test_size', 'host'),
        [
            (TestSize.SMALL, '127.0.0.1'),
            (TestSize.SMALL, '93.184.216.34'),
            (TestSize.MEDIUM, '93.184.216.34'),
            (TestSize.MEDIUM, 'example.com'),
            (TestSize.MEDIUM, '127.evil.attacker.com'),
        ],
    )
    def it_blocks_gethostbyaddr_on_hosts_the_size_forbids(
        self, mocker: MockerFixture, test_size: TestSize, host: str
    ) -> None:
        """Verify gethostbyaddr is refused before the lookup, naming the host it was given."""
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with (
            _blocker_over_stub('gethostbyaddr', real_gethostbyaddr, test_size),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.gethostbyaddr(host)

        assert exc_info.value.host == host
        real_gethostbyaddr.assert_not_called()

    @pytest.mark.parametrize('host', ['127.0.0.1', '::1', 'localhost', b'127.0.0.1'])
    def it_allows_gethostbyaddr_on_localhost_for_medium_tests__control(
        self, mocker: MockerFixture, host: str | bytes
    ) -> None:
        """Verify a medium test may still look up a loopback address or localhost.

        PASSES ON BASE: gethostbyaddr was not wrapped, so nothing was refused.
        """
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with _blocker_over_stub('gethostbyaddr', real_gethostbyaddr, TestSize.MEDIUM):
            assert socket.gethostbyaddr(host) == LOCAL_HOSTBYADDR

        real_gethostbyaddr.assert_called_once_with(host)

    @pytest.mark.parametrize(
        ('test_size', 'name'),
        [
            (TestSize.SMALL, ''),
            (TestSize.SMALL, 'localhost'),
            (TestSize.MEDIUM, 'example.com'),
            (TestSize.MEDIUM, ' example.com '),
            (TestSize.MEDIUM, '93.184.216.34'),
        ],
    )
    def it_blocks_getfqdn_on_hosts_the_size_forbids(
        self, mocker: MockerFixture, test_size: TestSize, name: str
    ) -> None:
        """Verify getfqdn is refused before it reaches gethostbyaddr, naming the stripped host."""
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with (
            _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, test_size),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getfqdn(name)

        assert exc_info.value.host == (name.strip() or 'localhost')
        real_gethostbyaddr.assert_not_called()

    def it_blocks_getfqdn_of_an_external_host_given_by_keyword(self, mocker: MockerFixture) -> None:
        """Verify getfqdn(name=...) is checked as that host, not as the local host the default names."""
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with (
            _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getfqdn(name='example.com')

        assert exc_info.value.host == 'example.com'
        real_gethostbyaddr.assert_not_called()

    def it_checks_lookups_again_after_the_one_inside_getfqdn_raised(self, mocker: MockerFixture) -> None:
        """Verify an exception inside getfqdn's own gethostbyaddr call does not leave later lookups unchecked."""
        real_gethostbyaddr = mocker.MagicMock(side_effect=RuntimeError('resolver broke'))

        with _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM):
            with pytest.raises(RuntimeError, match='resolver broke'):
                socket.getfqdn('')
            with pytest.raises(NetworkAccessViolationError):
                socket.gethostbyaddr('example.com')

        real_gethostbyaddr.assert_called_once()

    def it_blocks_getfqdn_of_a_bytes_wildcard_for_medium_tests(self, mocker: MockerFixture) -> None:
        """Verify b'0.0.0.0' is not taken for the local host: getfqdn() compares with str names and looks it up."""
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with (
            _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getfqdn(b'0.0.0.0')  # type: ignore[arg-type]

        assert exc_info.value.host == '0.0.0.0'  # noqa: S104
        real_gethostbyaddr.assert_not_called()

    @pytest.mark.parametrize(
        ('args', 'kwargs'),
        [
            ((), {}),
            (('',), {}),
            (('  ',), {}),
            ((b'',), {}),
            (('0.0.0.0',), {}),  # noqa: S104 - a name getfqdn() maps to the local host; nothing binds it
            (('::',), {}),
            ((), {'name': ''}),
            (('localhost',), {}),
            ((), {'name': '127.0.0.1'}),
        ],
    )
    def it_allows_getfqdn_of_the_local_host_for_medium_tests(
        self, mocker: MockerFixture, args: tuple[str | bytes, ...], kwargs: dict[str, str]
    ) -> None:
        """Verify getfqdn('') and its spellings name the local host, which a medium test may resolve.

        The real getfqdn then looks up gethostname(), which is not 'localhost', through the wrapped
        gethostbyaddr: that inner call was already checked as the local host, so it is not refused.

        PASSES ON BASE: neither function was wrapped, so nothing was refused.
        """
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM):
            assert socket.getfqdn(*args, **kwargs) == 'localhost'  # type: ignore[arg-type]  # the bytes case

        real_gethostbyaddr.assert_called_once()

    def it_records_a_warn_mode_getfqdn_of_an_external_host_once(self, mocker: MockerFixture) -> None:
        """Verify the gethostbyaddr call inside getfqdn does not report the same lookup again."""
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)
        violations: list[str] = []

        with _blocker_over_stubs(
            {'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM, EnforcementMode.WARN
        ) as blocker:
            blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
            socket.getfqdn('example.com')

        assert len(violations) == 1
        assert 'example.com' in violations[0]
        real_gethostbyaddr.assert_called_once_with('example.com')


@pytest.mark.small
class DescribeLocalhostDetection:
    """Tests for localhost detection logic."""

    @pytest.mark.parametrize(
        'host',
        [
            'localhost',
            'LOCALHOST',
            'LocalHost',
            '127.0.0.1',
            '127.0.0.255',
            '127.255.255.255',
            '::1',
            '0:0:0:0:0:0:0:1',
            '127.1.2.3',
            '::ffff:127.0.0.1',
        ],
    )
    def it_recognizes_localhost_variants(self, host: str) -> None:
        """Verify various localhost representations are recognized."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed(host, 80) is True

    @pytest.mark.parametrize(
        'host',
        [
            'example.com',
            '192.168.1.1',
            '10.0.0.1',
            '8.8.8.8',
            '::2',
            'localhost.localdomain',  # Not a standard localhost alias
        ],
    )
    def it_rejects_non_localhost_for_medium_tests(self, host: str) -> None:
        """Verify non-localhost hosts are blocked for medium tests."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed(host, 80) is False


# DNS names that merely start with '127.' resolve wherever their owner points them (#14).
LOOPBACK_LOOKALIKE_HOSTS = [
    '127.evil.attacker.com',
    '127.0.0.1.attacker.com',
    '127.anything',
    '127.',
]


@pytest.mark.small
class DescribeLocalhostAllowlistBypass:
    """The medium-test allowlist accepts real loopback addresses, never look-alike names."""

    @pytest.mark.parametrize('host', LOOPBACK_LOOKALIKE_HOSTS)
    def it_rejects_hostnames_that_start_with_a_loopback_prefix(self, host: str) -> None:
        """Verify a DNS name is not mistaken for a 127.0.0.0/8 address."""
        assert is_localhost(host) is False

    @pytest.mark.parametrize('host', [b'\x7f\x00\x00\x01', 2130706433, None])
    def it_fails_closed_on_hosts_that_are_not_strings(self, host: object) -> None:
        """Verify packed bytes, integers and None are refused, though ipaddress would parse the first two."""
        assert is_localhost(host) is False

    @pytest.mark.parametrize('host', [' 127.0.0.1', '[::1]', '::ffff:8.8.8.8', 'localhost.attacker.com'])
    def it_still_refuses_hosts_the_prefix_match_refused__control(self, host: str) -> None:
        """Verify padded, bracketed, non-loopback-mapped and localhost-prefixed hosts stay refused.

        PASSES ON BASE: the prefix match refused these too; they pin that parsing the address did not let them in.
        """
        assert is_localhost(host) is False

    @pytest.mark.parametrize('host', LOOPBACK_LOOKALIKE_HOSTS)
    def it_blocks_lookalike_hosts_for_medium_tests_in_both_adapters(self, host: str) -> None:
        """Verify neither adapter lets a look-alike name through the MEDIUM allowlist."""
        fake = FakeNetworkBlocker()
        real = SocketPatchingNetworkBlocker()
        fake.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
        real.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            assert fake.check_connection_allowed(host, 443) is False
            assert real.check_connection_allowed(host, 443) is False
        finally:
            real.deactivate()

    # These two tests swap the socket module's attributes by hand and restore them before returning.
    # mocker/monkeypatch restore at fixture teardown, which runs after the plugin's own per-test
    # blocker has been deactivated, so they would reinstall that blocker's patched socket for good.

    @pytest.mark.parametrize('method_name', ['connect', 'connect_ex'])
    def it_stops_a_medium_test_connecting_to_a_lookalike_host(self, method_name: str) -> None:
        """Verify the patched socket raises before the real connect resolves the name off-box."""
        connected: list[object] = []

        class RecordingSocket:
            """Stands in for the real socket class so nothing can leave the machine."""

            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def connect(self, address: object) -> None:
                connected.append(address)

            def connect_ex(self, address: object) -> int:
                connected.append(address)
                return 0

        socket_class = socket.socket
        socket.socket = RecordingSocket  # type: ignore[misc,assignment]
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                getattr(sock, method_name)(('127.evil.attacker.com', 443))
        finally:
            blocker.deactivate()
            socket.socket = socket_class  # type: ignore[misc]

        assert exc_info.value.host == '127.evil.attacker.com'
        assert connected == []

    @pytest.mark.parametrize('resolver_name', ['getaddrinfo', 'gethostbyname', 'gethostbyname_ex'])
    def it_stops_a_medium_test_resolving_a_lookalike_host(self, mocker: MockerFixture, resolver_name: str) -> None:
        """Verify the patched resolver raises before the lookup can leak the name to its nameserver."""
        resolver = getattr(socket, resolver_name)
        real_resolver = mocker.Mock()
        setattr(socket, resolver_name, real_resolver)
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        try:
            with pytest.raises(NetworkAccessViolationError):
                getattr(socket, resolver_name)('127.secret-token.attacker.com', 0)
        finally:
            blocker.deactivate()
            setattr(socket, resolver_name, resolver)

        real_resolver.assert_not_called()


class _RecordingSocket:
    """Stands in for the real socket class so no datagram can leave the process."""

    def __init__(self, family: int = socket.AF_INET, *args: object, **kwargs: object) -> None:
        self.family = family
        self.sent: list[tuple[str, tuple[object, ...]]] = []

    def sendto(self, data: bytes, *args: object) -> int:
        self.sent.append(('sendto', (data, *args)))
        return len(data)

    def sendmsg(self, buffers: list[bytes], *args: object) -> int:
        self.sent.append(('sendmsg', (buffers, *args)))
        return sum(len(buffer) for buffer in buffers)


@contextmanager
def _blocker_over_recording_socket(test_size: TestSize) -> Iterator[None]:
    """Activate a production blocker over _RecordingSocket, undoing both before returning.

    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    socket_class = socket.socket
    socket.socket = _RecordingSocket  # type: ignore[misc,assignment]
    try:
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            yield
        finally:
            blocker.deactivate()
    finally:
        socket.socket = socket_class  # type: ignore[misc]


# Fires only where unix-domain sockets do not exist (Windows), so the code path under test is absent
# by design; CI runs on Linux, where it never fires.
requires_af_unix = pytest.mark.skipif(
    not hasattr(socket, 'AF_UNIX'), reason='SKIPPED: this platform has no AF_UNIX (unix-domain sockets)'
)

# Each send names its destination in a different argument position.
SEND_WITH_DESTINATION = {
    'sendto': lambda sock, address: sock.sendto(b'x', address),
    'sendto_with_flags': lambda sock, address: sock.sendto(b'x', 0, address),
    'sendmsg': lambda sock, address: sock.sendmsg([b'x'], [], 0, address),
}


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerSendDestinations:
    """sendto()/sendmsg() with a destination go through the same check as connect() (#35).

    A connectionless socket sends to the address it is given without ever calling connect(), so
    these destinations used to reach the real socket unchecked on every address family.
    """

    @pytest.mark.parametrize('send_name', SEND_WITH_DESTINATION)
    @pytest.mark.parametrize(
        ('test_size', 'address'),
        [
            (TestSize.SMALL, ('127.0.0.1', 53)),
            (TestSize.SMALL, ('8.8.8.8', 53)),
            (TestSize.MEDIUM, ('8.8.8.8', 53)),
            (TestSize.MEDIUM, ('127.evil.attacker.com', 53)),
        ],
    )
    def it_blocks_ip_destinations_the_size_forbids(
        self, send_name: str, test_size: TestSize, address: tuple[str, int]
    ) -> None:
        """Verify an IP destination is refused before the datagram reaches the real socket."""
        with _blocker_over_recording_socket(test_size):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                SEND_WITH_DESTINATION[send_name](sock, address)

        assert (exc_info.value.host, exc_info.value.port) == address
        assert sock.sent == []

    @pytest.mark.parametrize('send_name', SEND_WITH_DESTINATION)
    @pytest.mark.parametrize(
        ('test_size', 'address'),
        [
            (TestSize.MEDIUM, ('127.0.0.1', 53)),
            (TestSize.MEDIUM, ('::1', 53, 0, 0)),
            (TestSize.LARGE, ('8.8.8.8', 53)),
            (TestSize.XLARGE, ('8.8.8.8', 53)),
        ],
    )
    def it_allows_ip_destinations_the_size_permits__control(
        self, send_name: str, test_size: TestSize, address: tuple[object, ...]
    ) -> None:
        """Verify localhost (medium) and any host (large, xlarge) still reach the real socket.

        PASSES ON BASE: nothing was checked before, so these were sent too.
        """
        with _blocker_over_recording_socket(test_size):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            assert SEND_WITH_DESTINATION[send_name](sock, address) == 1

        assert len(sock.sent) == 1

    @requires_af_unix
    @pytest.mark.parametrize('send_name', SEND_WITH_DESTINATION)
    def it_blocks_unix_destinations_for_small_tests(self, send_name: str) -> None:
        """Verify a unix datagram to a path such as /dev/log is refused and labelled without a port."""
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                SEND_WITH_DESTINATION[send_name](sock, '/dev/log')

        assert exc_info.value.host == 'unix:/dev/log'
        assert exc_info.value.port is None
        assert sock.sent == []

    @requires_af_unix
    @pytest.mark.parametrize('send_name', SEND_WITH_DESTINATION)
    @pytest.mark.parametrize('test_size', [TestSize.MEDIUM, TestSize.LARGE, TestSize.XLARGE])
    def it_allows_unix_destinations_for_medium_and_larger_tests__control(
        self, send_name: str, test_size: TestSize
    ) -> None:
        """Verify a unix datagram, local IPC, still reaches the real socket for medium and larger tests.

        PASSES ON BASE: nothing was checked before.
        """
        with _blocker_over_recording_socket(test_size):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            assert SEND_WITH_DESTINATION[send_name](sock, '/dev/log') == 1

    @pytest.mark.parametrize('send_name', SEND_WITH_DESTINATION)
    def it_blocks_other_family_destinations_for_medium_tests(self, send_name: str) -> None:
        """Verify a family that is neither IP nor AF_UNIX is refused for medium tests.

        The stand-in opens no real socket, so AF_UNSPEC, which every platform defines, stands in for
        netlink, packet or bluetooth; the integration tests send nothing on those families.
        """
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_UNSPEC, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                SEND_WITH_DESTINATION[send_name](sock, (0, 0))

        assert exc_info.value.host == 'AF_UNSPEC:(0, 0)'
        assert sock.sent == []

    @pytest.mark.parametrize(
        'args',
        [
            ([b'x'],),
            ([b'x'], []),
            ([b'x'], [], 0),
            ([b'x'], [], 0, None),
        ],
    )
    def it_leaves_sendmsg_without_a_destination_to_the_connected_peer__control(self, args: tuple[object, ...]) -> None:
        """Verify sendmsg() with no (or a None) address is not a violation: connect() named that peer.

        PASSES ON BASE: sendmsg() was never checked.
        """
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            assert sock.sendmsg(*args) == 1

        assert sock.sent == [('sendmsg', args)]


class _RecordingSSLMethods:
    """Stands in for ssl.SSLSocket's connect(), connect_ex() and sendto(), so nothing leaves the process."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def stubs(self) -> dict[str, object]:
        """Return a recording function per method, each with the parameter names of the real one."""

        def connect(_sock: ssl.SSLSocket, addr: object) -> None:
            self.calls.append(('connect', (addr,), {}))

        def connect_ex(_sock: ssl.SSLSocket, addr: object) -> int:
            self.calls.append(('connect_ex', (addr,), {}))
            return 0

        def sendto(_sock: ssl.SSLSocket, data: bytes, flags_or_addr: object, addr: object = None) -> int:
            self.calls.append(('sendto', (data, flags_or_addr), {'addr': addr}))
            return len(data)

        return {'connect': connect, 'connect_ex': connect_ex, 'sendto': sendto}


@contextmanager
def _blocker_over_ssl_stubs(test_size: TestSize) -> Iterator[tuple[ssl.SSLSocket, _RecordingSSLMethods]]:
    """Activate a production blocker over recording ssl.SSLSocket methods, undoing both before returning.

    Yields an unconnected SSLSocket (no handshake, no certificates loaded) and the recorder.
    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    recorder = _RecordingSSLMethods()
    reals = {name: vars(ssl.SSLSocket)[name] for name in ('connect', 'connect_ex', 'sendto')}
    sock = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_socket(
        socket.socket(socket.AF_INET, socket.SOCK_STREAM),
        server_hostname='localhost',
        do_handshake_on_connect=False,
    )
    try:
        for name, stub in recorder.stubs().items():
            setattr(ssl.SSLSocket, name, stub)
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            yield sock, recorder
        finally:
            blocker.deactivate()
    finally:
        for name, real in reals.items():
            setattr(ssl.SSLSocket, name, real)
        sock.close()


# Each call names its destination differently: SSLSocket.sendto(data, flags_or_addr, addr=None).
SSL_CALLS_WITH_DESTINATION = {
    'connect': lambda sock, address: sock.connect(address),
    'connect_ex': lambda sock, address: sock.connect_ex(address),
    'sendto': lambda sock, address: sock.sendto(b'x', address),
    'sendto_with_flags': lambda sock, address: sock.sendto(b'x', 0, address),
    'sendto_with_addr_keyword': lambda sock, address: sock.sendto(b'x', 0, addr=address),
    'connect_with_addr_keyword': lambda sock, address: sock.connect(addr=address),
    'connect_ex_with_addr_keyword': lambda sock, address: sock.connect_ex(addr=address),
    'sendto_with_flags_or_addr_keyword': lambda sock, address: sock.sendto(b'x', flags_or_addr=address),
}


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerSSLSockets:
    """ssl.SSLSocket's destinations go through the same check as the patched socket's (#40).

    SSLSocket subclasses the socket class bound when ssl was imported, not the patched one, so a
    wrapped socket's connect(), connect_ex() and sendto() (TCP Fast Open) reached the OS unchecked.
    """

    @pytest.mark.parametrize('call_name', SSL_CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize(
        ('test_size', 'address'),
        [
            (TestSize.SMALL, ('127.0.0.1', 443)),
            (TestSize.SMALL, ('93.184.216.34', 443)),
            (TestSize.MEDIUM, ('93.184.216.34', 443)),
            (TestSize.MEDIUM, ('127.evil.attacker.com', 443)),
        ],
    )
    def it_blocks_destinations_the_size_forbids(
        self, call_name: str, test_size: TestSize, address: tuple[str, int]
    ) -> None:
        """Verify an SSLSocket destination is refused before it reaches the real method."""
        with (
            _blocker_over_ssl_stubs(test_size) as (sock, recorder),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            SSL_CALLS_WITH_DESTINATION[call_name](sock, address)

        assert (exc_info.value.host, exc_info.value.port) == address
        assert recorder.calls == []

    @pytest.mark.parametrize('call_name', SSL_CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize(
        ('test_size', 'address'),
        [
            (TestSize.MEDIUM, ('127.0.0.1', 443)),
            (TestSize.MEDIUM, ('localhost', 443)),
            (TestSize.LARGE, ('93.184.216.34', 443)),
            (TestSize.XLARGE, ('93.184.216.34', 443)),
        ],
    )
    def it_allows_destinations_the_size_permits__control(
        self, call_name: str, test_size: TestSize, address: tuple[str, int]
    ) -> None:
        """Verify localhost (medium) and any host (large, xlarge) still reach the real method.

        PASSES ON BASE: SSLSocket was never checked, so these reached it too.
        """
        with _blocker_over_ssl_stubs(test_size) as (sock, recorder):
            SSL_CALLS_WITH_DESTINATION[call_name](sock, address)

        assert len(recorder.calls) == 1

    def it_calls_a_mocked_ssl_method_as_it_was_called_before__control(self, mocker: MockerFixture) -> None:
        """Verify a MagicMock a fixture put on SSLSocket still gets the address alone, not the socket.

        PASSES ON BASE: nothing stood in front of SSLSocket.connect, so the mock was called directly.
        """
        address = ('127.0.0.1', 443)
        real = vars(ssl.SSLSocket)['connect']
        mocked = mocker.MagicMock()
        sock = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_socket(
            socket.socket(socket.AF_INET, socket.SOCK_STREAM),
            server_hostname='localhost',
            do_handshake_on_connect=False,
        )
        blocker = SocketPatchingNetworkBlocker()
        try:
            setattr(ssl.SSLSocket, 'connect', mocked)  # noqa: B010 - mypy refuses the plain assignment
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            try:
                sock.connect(address)
            finally:
                blocker.deactivate()
        finally:
            setattr(ssl.SSLSocket, 'connect', real)  # noqa: B010
            sock.close()

        mocked.assert_called_once_with(address)

    def it_restores_the_ssl_socket_methods_on_deactivate_and_reset(self) -> None:
        """Verify deactivate() and reset() put back the SSLSocket methods activate() wrapped."""
        originals = {name: vars(ssl.SSLSocket)[name] for name in ('connect', 'connect_ex', 'sendto')}
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        wrapped = {name: vars(ssl.SSLSocket)[name] for name in originals}
        blocker.deactivate()
        restored_by_deactivate = {name: vars(ssl.SSLSocket)[name] for name in originals}
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.reset()

        assert all(wrapped[name] is not originals[name] for name in originals)
        assert restored_by_deactivate == originals
        assert {name: vars(ssl.SSLSocket)[name] for name in originals} == originals


@pytest.mark.small
class DescribeNetworkModeEnum:
    """Tests for the NetworkMode enum."""

    def it_has_block_all_value(self) -> None:
        """Verify BLOCK_ALL value is correct."""
        assert NetworkMode.BLOCK_ALL.value == 'block_all'

    def it_has_localhost_only_value(self) -> None:
        """Verify LOCALHOST_ONLY value is correct."""
        assert NetworkMode.LOCALHOST_ONLY.value == 'localhost'

    def it_has_allow_all_value(self) -> None:
        """Verify ALLOW_ALL value is correct."""
        assert NetworkMode.ALLOW_ALL.value == 'allow_all'


@pytest.mark.small
class DescribeTestSizeNetworkMode:
    """Tests for TestSize.network_mode property."""

    def it_maps_small_to_block_all(self) -> None:
        """Verify small tests map to BLOCK_ALL network mode."""
        assert TestSize.SMALL.network_mode == NetworkMode.BLOCK_ALL

    def it_maps_medium_to_localhost_only(self) -> None:
        """Verify medium tests map to LOCALHOST_ONLY network mode."""
        assert TestSize.MEDIUM.network_mode == NetworkMode.LOCALHOST_ONLY

    def it_maps_large_to_allow_all(self) -> None:
        """Verify large tests map to ALLOW_ALL network mode."""
        assert TestSize.LARGE.network_mode == NetworkMode.ALLOW_ALL

    def it_maps_xlarge_to_allow_all(self) -> None:
        """Verify xlarge tests map to ALLOW_ALL network mode."""
        assert TestSize.XLARGE.network_mode == NetworkMode.ALLOW_ALL
