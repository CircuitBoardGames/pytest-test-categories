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

import copy
import pickle
import socket
import ssl
import threading
from asyncio import (
    proactor_events,
    selector_events,
)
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
    from collections.abc import (
        Callable,
        Iterator,
    )

    from pytest_mock import MockerFixture


# Every attribute the production blocker replaces while it is active, by owner and name.
RESOLVER_NAMES = ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'getnameinfo', 'gethostbyaddr', 'getfqdn')
PATCH_POINTS = (
    (socket, 'socket'),
    *((socket, name) for name in RESOLVER_NAMES),
    (ssl.SSLSocket, '_real_connect'),
    (ssl.SSLSocket, 'sendto'),
    (selector_events._SelectorDatagramTransport, 'sendto'),
    (proactor_events._ProactorDatagramTransport, 'sendto'),
)


def _patch_point_values() -> dict[tuple[object, str], object]:
    """Return what each patch point holds now, read from the owner's own namespace."""
    return {(owner, name): vars(owner)[name] for owner, name in PATCH_POINTS}


def _put_back(values: dict[tuple[object, str], object]) -> None:
    """Put every patch point back as _patch_point_values() read it, whatever a blocker left there."""
    for (owner, name), value in values.items():
        setattr(owner, name, value)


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

    def it_records_an_attempt_that_has_no_port(self) -> None:
        """Verify a destination without a port (a name lookup, a unix socket) is recorded, not refused by the model."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert blocker.check_connection_allowed('localhost', None) is True
        assert blocker.connection_attempts == [
            ConnectionAttempt(host='localhost', port=None, test_nodeid='', allowed=True)
        ]

    def it_warns_about_a_violation_that_has_no_port_without_appending_one(self) -> None:
        """Verify a WARN-mode violation on a portless address names it as the production adapter does."""
        blocker = FakeNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)

        blocker.on_violation('unix:/var/run/docker.sock', None, 'test_mod.py::test_fn')

        assert blocker.warnings == ['Network access violation: unix:/var/run/docker.sock in test test_mod.py::test_fn']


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
            patched = _patch_point_values()

            first.reset()

            assert _patch_point_values() == patched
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

    @pytest.mark.parametrize(
        'copy_blocker',
        [
            copy.deepcopy,
            lambda blocker: blocker.model_copy(deep=True),
            lambda blocker: pickle.loads(pickle.dumps(blocker)),  # noqa: S301 - our own bytes, made a line above
        ],
        ids=['deepcopy', 'model_copy_deep', 'pickle'],
    )
    def it_copies_and_pickles_a_blocker_that_has_been_used(self, copy_blocker: Callable[[object], object]) -> None:
        """Verify a blocker holds nothing that cannot be copied once it has been activated and deactivated."""
        blocker = SocketPatchingNetworkBlocker(current_test_nodeid='test_mod.py::test_fn')
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.deactivate()

        copied = copy_blocker(blocker)

        assert isinstance(copied, SocketPatchingNetworkBlocker)
        assert (copied.state, copied.current_test_nodeid) == (BlockerState.INACTIVE, 'test_mod.py::test_fn')

    @pytest.mark.parametrize(
        'copy_blocker',
        [copy.deepcopy, lambda blocker: blocker.model_copy(deep=True)],
        ids=['deepcopy', 'model_copy_deep'],
    )
    def it_deep_copies_an_active_blocker_whose_copy_leaves_the_patches_alone(
        self, copy_blocker: Callable[[SocketPatchingNetworkBlocker], SocketPatchingNetworkBlocker]
    ) -> None:
        """Verify a deep copy of an active blocker can be made, and deactivating it undoes nothing it did not do."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        try:
            patched = _patch_point_values()

            copy_blocker(blocker).deactivate()

            assert _patch_point_values() == patched
        finally:
            blocker.reset()


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerAfterDeactivation:
    """A wrapper outlives its blocker: kept by a caller, or left under another blocker's patch (#43).

    Each kept enforcing the test size its blocker last had, and a blocker deactivated before one
    activated on top of it restored over the newer one's patch and had its own put back for good.
    """

    def it_lets_a_kept_resolver_wrapper_resolve_once_its_blocker_is_deactivated(self) -> None:
        """Verify `from socket import gethostbyname` taken in a small test does not refuse lookups afterwards."""
        with _blocker_over_stub('gethostbyname', lambda host: f'resolved:{host}', TestSize.SMALL):
            kept = socket.gethostbyname

        assert kept('example.invalid') == 'resolved:example.invalid'

    def it_lets_a_socket_made_during_activation_send_once_its_blocker_is_deactivated(self) -> None:
        """Verify a socket made in a small test is not refused by that test's rules after it ends."""
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        assert sock.sendto(b'x', ('93.184.216.34', 53)) == 1
        assert sock.sent == [('sendto', (b'x', ('93.184.216.34', 53)))]

    def it_lets_a_kept_ssl_socket_method_send_once_its_blocker_is_deactivated(self) -> None:
        """Verify an SSLSocket method taken while a small test ran does not refuse sends afterwards."""
        with _blocker_over_ssl_stubs(TestSize.SMALL) as (sock, recorder):
            kept = vars(ssl.SSLSocket)['sendto']

        assert kept(sock, b'x', ('93.184.216.34', 443)) == 1
        assert recorder.calls == [('sendto', (b'x', ('93.184.216.34', 443)), {'addr': None})]

    def it_keeps_the_inner_blocker_enforcing_when_the_outer_one_is_deactivated_first(
        self, mocker: MockerFixture
    ) -> None:
        """Verify deactivating the outer blocker does not remove the inner one's resolver check."""
        real_gethostbyname = mocker.MagicMock(return_value='127.0.0.1')
        before = _patch_point_values()
        socket.gethostbyname = real_gethostbyname
        outer = SocketPatchingNetworkBlocker()
        inner = SocketPatchingNetworkBlocker()
        try:
            outer.activate(TestSize.SMALL, EnforcementMode.STRICT)
            inner.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            outer.deactivate()

            assert socket.gethostbyname('localhost') == '127.0.0.1'
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                socket.gethostbyname('example.com')
        finally:
            inner.reset()
            outer.reset()
            _put_back(before)

        assert exc_info.value.test_size == TestSize.MEDIUM
        real_gethostbyname.assert_called_once_with('localhost')

    def it_restores_every_patch_point_when_nested_blockers_are_deactivated_out_of_order(self) -> None:
        """Verify the outer blocker's wrappers are not left installed by the inner one's deactivate()."""
        before = _patch_point_values()
        outer = SocketPatchingNetworkBlocker()
        inner = SocketPatchingNetworkBlocker()
        try:
            outer.activate(TestSize.SMALL, EnforcementMode.STRICT)
            inner.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            outer.deactivate()
            inner.deactivate()

            after = _patch_point_values()
        finally:
            _put_back(before)

        assert after == before


class _ShortLookingAddress(tuple):
    """An address whose len() says 1. The real socket and resolver read the tuple itself, not this override."""

    __slots__ = ()

    def __len__(self) -> int:
        return 1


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

    def it_reads_a_getnameinfo_sockaddr_with_tuples_own_methods__control(self, mocker: MockerFixture) -> None:
        """Verify a tuple subclass that lies about its length is checked as the sockaddr getnameinfo() reads.

        PASSES ON BASE: the base never asked a sockaddr its length. The first version of this change did,
        took the subclass for an argument the resolver rejects and passed the call on unchecked.
        """
        real_getnameinfo = mocker.MagicMock()

        with (
            _blocker_over_stub('getnameinfo', real_getnameinfo, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getnameinfo(_ShortLookingAddress(('93.184.216.34', 80)), 0)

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

    @pytest.mark.parametrize(
        ('resolver_name', 'args', 'host'),
        [
            ('getaddrinfo', ('example.com', 443), 'example.com'),
            ('gethostbyname', ('example.com',), 'example.com'),
            ('gethostbyname_ex', ('example.com',), 'example.com'),
            ('getnameinfo', (('93.184.216.34', 443), 0), '93.184.216.34'),
            ('gethostbyaddr', ('93.184.216.34',), '93.184.216.34'),
        ],
    )
    def it_reports_a_lookup_as_a_name_lookup_without_a_port(
        self, mocker: MockerFixture, resolver_name: str, args: tuple[object, ...], host: str
    ) -> None:
        """Verify a refused lookup names the host and the resolver, not a connection to host:0."""
        real_resolver = mocker.MagicMock()

        with (
            _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            getattr(socket, resolver_name)(*args)

        assert (exc_info.value.host, exc_info.value.port) == (host, None)
        assert exc_info.value.what_happened == f'Attempted name lookup of {host} (socket.{resolver_name}())'
        assert f'{host}:0' not in str(exc_info.value)

    def it_records_a_warn_mode_lookup_as_a_name_lookup(self, mocker: MockerFixture) -> None:
        """Verify the violation a WARN-mode lookup records says what was looked up, with no port."""
        violations: list[str] = []

        with _blocker_over_stubs(
            {'getaddrinfo': mocker.MagicMock(return_value=[])}, TestSize.MEDIUM, EnforcementMode.WARN
        ) as blocker:
            blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
            socket.getaddrinfo('example.com', 443)

        assert violations == ['Attempted name lookup of example.com (socket.getaddrinfo())']

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        ('call', 'error'),
        [
            pytest.param(lambda: socket.getfqdn(None), AttributeError, id='getfqdn_none'),
            pytest.param(lambda: socket.getfqdn(123), AttributeError, id='getfqdn_int'),
            pytest.param(lambda: socket.gethostbyname(None), TypeError, id='gethostbyname_none'),
            pytest.param(lambda: socket.gethostbyname_ex(memoryview(b'x')), TypeError, id='gethostbyname_ex_view'),
            pytest.param(lambda: socket.gethostbyaddr(123), TypeError, id='gethostbyaddr_int'),
            pytest.param(lambda: socket.gethostbyaddr(), TypeError, id='gethostbyaddr_no_argument'),
            pytest.param(lambda: socket.getaddrinfo(bytearray(b'localhost'), 0), TypeError, id='getaddrinfo_bytearray'),
            pytest.param(lambda: socket.getaddrinfo(123, 80), TypeError, id='getaddrinfo_int'),
            pytest.param(lambda: socket.getnameinfo(None, 0), TypeError, id='getnameinfo_none'),
            pytest.param(lambda: socket.getnameinfo((b'127.0.0.1', 80), 0), TypeError, id='getnameinfo_bytes_host'),
            pytest.param(lambda: socket.getnameinfo(('127.0.0.1',), 0), TypeError, id='getnameinfo_short_sockaddr'),
        ],
    )
    def it_raises_the_real_resolvers_error_for_an_argument_it_rejects(
        self, test_size: TestSize, call: Callable[[], object], error: type[Exception]
    ) -> None:
        """Verify an argument the real resolver rejects before any lookup gets its error, not a violation.

        The real resolvers are called: each raises on the argument's type, so nothing is looked up.
        gethostbyaddr() with no argument PASSES ON BASE: a call naming no host was passed on before.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            with pytest.raises(error) as exc_info:
                call()
        finally:
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)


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

    def it_says_a_small_test_building_an_http_server_made_a_name_lookup(self, mocker: MockerFixture) -> None:
        """Verify getfqdn('127.0.0.1'), which HTTPServer makes on bind, is reported as a lookup and says who makes it.

        It was 'a network connection to 127.0.0.1:0' with HTTP mocking libraries as the fix.
        """
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)

        with (
            _blocker_over_stubs({'getfqdn': REAL_GETFQDN, 'gethostbyaddr': real_gethostbyaddr}, TestSize.SMALL),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getfqdn('127.0.0.1')

        remediation = ' '.join(exc_info.value.remediation)
        assert exc_info.value.what_happened == 'Attempted name lookup of 127.0.0.1 (socket.getfqdn())'
        assert 'http.server.HTTPServer' in remediation
        assert 'responses' not in remediation
        real_gethostbyaddr.assert_not_called()


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerResolverGuard:
    """The guard that lets getfqdn() look its own host up is per thread (#43).

    Medium: the test starts a thread, which the thread monitor reports in small tests.
    """

    def it_still_checks_a_lookup_another_thread_makes_while_getfqdn_resolves(self, mocker: MockerFixture) -> None:
        """Verify a lookup in a second thread during getfqdn('') is checked, not waved through by the guard.

        PASSES ON BASE: the guard was thread-local already; no test held it.
        """
        real_gethostbyaddr = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)
        outcomes: list[object] = []

        def look_up_elsewhere() -> None:
            try:
                outcomes.append(socket.gethostbyaddr('example.com'))
            except NetworkAccessViolationError as exc:
                outcomes.append(exc)

        def getfqdn_looking_up_in_another_thread(name: str = '') -> str:
            worker = threading.Thread(target=look_up_elsewhere)
            worker.start()
            worker.join()
            return f'fqdn:{name}'

        with _blocker_over_stubs(
            {'getfqdn': getfqdn_looking_up_in_another_thread, 'gethostbyaddr': real_gethostbyaddr}, TestSize.MEDIUM
        ):
            assert socket.getfqdn('') == 'fqdn:'

        assert [type(outcome) for outcome in outcomes] == [NetworkAccessViolationError]
        real_gethostbyaddr.assert_not_called()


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

    def connect(self, address: object) -> None:
        self.sent.append(('connect', (address,)))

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

# connect() and every send that names a destination: all go through the one destination check.
CALLS_WITH_DESTINATION = {'connect': lambda sock, address: sock.connect(address), **SEND_WITH_DESTINATION}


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

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize('host', [b'127.0.0.1', bytearray(b'127.0.0.1'), b'localhost', b'::1'])
    def it_allows_a_bytes_loopback_host_for_medium_tests(self, call_name: str, host: bytes | bytearray) -> None:
        """Verify a bytes host, which the real socket accepts, is checked as the host it spells (#43)."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            CALLS_WITH_DESTINATION[call_name](sock, (host, 53))

        assert len(sock.sent) == 1

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_names_a_bytes_external_host_as_text(self, call_name: str) -> None:
        """Verify a refused bytes host is reported as the address it spells, not as a bytes object."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (b'93.184.216.34', 53))

        assert (exc_info.value.host, exc_info.value.port) == ('93.184.216.34', 53)
        assert sock.sent == []

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_reads_an_address_with_tuples_own_methods(self, call_name: str) -> None:
        """Verify a tuple subclass that lies about its length is checked as the address the real socket reads.

        The real socket reads an address with tuple's own methods, whatever a subclass overrides. Asking
        the subclass instead refused the call under a made-up host ("AF_INET:(...)"), and, once malformed
        addresses were left to the real socket, let it through unchecked.
        """
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, _ShortLookingAddress(('93.184.216.34', 53)))

        assert exc_info.value.host == '93.184.216.34'
        assert sock.sent == []


class _RecordingSSLMethods:
    """Stands in for ssl.SSLSocket's _real_connect() and sendto(), so nothing leaves the process.

    connect() and connect_ex() are left real: each is a call to _real_connect().
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def stubs(self) -> dict[str, object]:
        """Return a recording function per method, each with the parameter names of the real one."""

        def _real_connect(_sock: ssl.SSLSocket, addr: object, connect_ex: bool) -> int | None:  # noqa: FBT001
            self.calls.append(('_real_connect', (addr, connect_ex), {}))
            return 0 if connect_ex else None

        def sendto(_sock: ssl.SSLSocket, data: bytes, flags_or_addr: object, addr: object = None) -> int:
            self.calls.append(('sendto', (data, flags_or_addr), {'addr': addr}))
            return len(data)

        return {'_real_connect': _real_connect, 'sendto': sendto}


def _unconnected_ssl_socket(family: int = socket.AF_INET) -> ssl.SSLSocket:
    """Wrap a fresh stream socket for TLS without a handshake: no certificates are loaded, nothing connects."""
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_socket(
        socket.socket(family, socket.SOCK_STREAM),
        server_hostname='localhost',
        do_handshake_on_connect=False,
    )


@contextmanager
def _blocker_over_ssl_stubs(test_size: TestSize) -> Iterator[tuple[ssl.SSLSocket, _RecordingSSLMethods]]:
    """Activate a production blocker over recording ssl.SSLSocket methods, undoing both before returning.

    Yields an unconnected SSLSocket (no handshake, no certificates loaded) and the recorder.
    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    recorder = _RecordingSSLMethods()
    reals = {name: vars(ssl.SSLSocket)[name] for name in ('_real_connect', 'sendto')}
    sock = _unconnected_ssl_socket()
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
    '_real_connect': lambda sock, address: sock._real_connect(address, False),  # noqa: FBT003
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

    @pytest.mark.parametrize('call_name', SSL_CALLS_WITH_DESTINATION)
    def it_allows_a_bytes_loopback_host_for_medium_tests(self, call_name: str) -> None:
        """Verify a bytes loopback host, which the real socket accepts, reaches the real method (#43).

        The _real_connect case PASSES ON BASE: nothing stood in front of that method there, so every host reached it.
        """
        with _blocker_over_ssl_stubs(TestSize.MEDIUM) as (sock, recorder):
            SSL_CALLS_WITH_DESTINATION[call_name](sock, (b'127.0.0.1', 443))

        assert len(recorder.calls) == 1

    def it_calls_a_mocked_ssl_method_as_it_was_called_before__control(self, mocker: MockerFixture) -> None:
        """Verify a MagicMock a fixture put on SSLSocket still gets the address alone, not the socket.

        PASSES ON BASE: nothing stood in front of SSLSocket.connect, so the mock was called directly.
        """
        address = ('127.0.0.1', 443)
        real = vars(ssl.SSLSocket)['sendto']
        mocked = mocker.MagicMock()
        sock = _unconnected_ssl_socket()
        blocker = SocketPatchingNetworkBlocker()
        try:
            setattr(ssl.SSLSocket, 'sendto', mocked)  # noqa: B010 - mypy refuses the plain assignment
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            try:
                sock.sendto(b'x', address)
            finally:
                blocker.deactivate()
        finally:
            setattr(ssl.SSLSocket, 'sendto', real)  # noqa: B010
            sock.close()

        mocked.assert_called_once_with(b'x', address)

    def it_restores_the_class_methods_on_deactivate_and_reset(self) -> None:
        """Verify deactivate() and reset() put back the SSLSocket and datagram transport methods activate() wrapped."""
        owners = {
            'ssl._real_connect': (ssl.SSLSocket, '_real_connect'),
            'ssl.sendto': (ssl.SSLSocket, 'sendto'),
            'selector.sendto': (selector_events._SelectorDatagramTransport, 'sendto'),
            'proactor.sendto': (proactor_events._ProactorDatagramTransport, 'sendto'),
        }
        originals = {key: vars(owner)[name] for key, (owner, name) in owners.items()}
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        wrapped = {key: vars(owner)[name] for key, (owner, name) in owners.items()}
        blocker.deactivate()
        restored_by_deactivate = {key: vars(owner)[name] for key, (owner, name) in owners.items()}
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        blocker.reset()

        assert [key for key in owners if wrapped[key] is originals[key]] == []
        assert restored_by_deactivate == originals
        assert {key: vars(owner)[name] for key, (owner, name) in owners.items()} == originals


# Calls the real socket answers with TypeError before it reaches the network: a malformed
# address, a missing one, or arguments the method does not take.
MALFORMED_CALLS = {
    'sendto_flags_without_address': lambda sock: sock.sendto(b'x', 0),
    'sendto_flags_and_none': lambda sock: sock.sendto(b'x', 0, None),
    'connect_one_element_tuple': lambda sock: sock.connect(('127.0.0.1',)),
    'connect_ex_three_element_tuple': lambda sock: sock.connect_ex(('127.0.0.1', 9, 0)),
    'connect_list': lambda sock: sock.connect(['127.0.0.1', 9]),
    'connect_none_host': lambda sock: sock.connect((None, 9)),
    'connect_text_port': lambda sock: sock.connect(('127.0.0.1', 'discard')),
    'connect_float_port': lambda sock: sock.connect(('127.0.0.1', 9.0)),
    'connect_extra_argument': lambda sock: sock.connect(('127.0.0.1', 9), 0),
    'connect_address_keyword': lambda sock: sock.connect(address=('127.0.0.1', 9)),
    'sendto_extra_argument': lambda sock: sock.sendto(b'x', 0, ('127.0.0.1', 9), 0),
}

# sendmsg() exists on the plain socket only: SSLSocket.sendmsg always raises NotImplementedError.
MALFORMED_PLAIN_SOCKET_CALLS = {
    **MALFORMED_CALLS,
    'sendmsg_extra_argument': lambda sock: sock.sendmsg([b'x'], [], 0, ('127.0.0.1', 9), 0),
}


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerTypeErrors:
    """A malformed call gets the real method's TypeError at every size, not a violation (#43).

    At small and medium the wrappers checked whatever stood where an address goes and reported it,
    though the real method rejects the call before it reaches the network. The real methods are
    called: each raises TypeError on the arguments, so nothing connects or sends.
    Some cases PASS ON BASE for the plain socket, whose wrapper already passed those on.
    """

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('call_name', MALFORMED_PLAIN_SOCKET_CALLS)
    def it_raises_the_real_type_error_on_a_socket(self, test_size: TestSize, call_name: str) -> None:
        """Verify the patched socket class passes a malformed call to the real method.

        PASSES ON BASE: sendto_flags_and_none, connect_extra_argument and sendto_extra_argument only, which
        got the real TypeError there too; the other nine were violations.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError) as exc_info:
                MALFORMED_PLAIN_SOCKET_CALLS[call_name](sock)
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('call_name', MALFORMED_CALLS)
    def it_raises_the_real_type_error_on_an_ssl_socket(self, test_size: TestSize, call_name: str) -> None:
        """Verify the SSLSocket wrappers pass a malformed call to the real method.

        PASSES ON BASE: connect_address_keyword only, which got a TypeError there too; the other ten were violations.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = _unconnected_ssl_socket()
        try:
            with pytest.raises(TypeError) as exc_info:
                MALFORMED_CALLS[call_name](sock)
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)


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
