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
import sys
import threading
from asyncio import (
    proactor_events,
    selector_events,
)
from contextlib import (
    contextmanager,
    suppress,
)
from typing import TYPE_CHECKING

import pytest
from icontract import ViolationError

from pytest_test_categories.adapters import network as network_adapter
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

# A call of each resolver about host, with the arguments the real one takes: getnameinfo() takes it in a sockaddr.
RESOLVER_ARGUMENTS: dict[str, Callable[[object], tuple[object, ...]]] = {
    'getaddrinfo': lambda host: (host, 80),
    'gethostbyname': lambda host: (host,),
    'gethostbyname_ex': lambda host: (host,),
    'getnameinfo': lambda host: ((host, 80), 0),
    'gethostbyaddr': lambda host: (host,),
    'getfqdn': lambda host: (host,),
}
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

    @pytest.mark.parametrize(
        ('call_name', 'call'),
        [
            ('connect', lambda sock, address: sock.connect(address)),
            ('connect_ex', lambda sock, address: sock.connect_ex(address)),
            ('sendmsg', lambda sock, address: sock.sendmsg([b'x'], [], 0, address)),
        ],
    )
    def it_lets_a_socket_made_during_activation_reach_any_destination_once_its_blocker_is_deactivated(
        self, call_name: str, call: Callable[[socket.socket, tuple[str, int]], object]
    ) -> None:
        """Verify each of the socket's checked methods stops checking with the activation that made the class (#51).

        The sendto() test above held only sendto()'s guard: connect() checking whatever the activation's state
        passed every network test.

        PASSES ON BASE: the base's methods already stopped checking; no test held any guard but sendto()'s.
        """
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        call(sock, ('93.184.216.34', 53))

        assert [method for method, _ in sock.sent] == [call_name]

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

    def it_wraps_what_a_released_wrapper_wrapped_when_it_was_left_installed(self) -> None:
        """Verify activating over a wrapper a deactivated blocker left installed wraps what that wrapper wrapped (#51).

        A blocker deactivated under another patch (a test's mock) leaves its wrapper under that patch, and
        undoing the patch puts the dead wrapper back. The next activation must not build on it.

        PASSES ON BASE: the base already wrapped what a released wrapper wrapped; no test held it.
        """
        before = _patch_point_values()
        socket_class = socket.socket
        first = SocketPatchingNetworkBlocker()
        second = SocketPatchingNetworkBlocker()
        try:
            first.activate(TestSize.SMALL, EnforcementMode.STRICT)
            first_class = socket.socket
            socket.socket = _RecordingSocket  # type: ignore[misc,assignment]
            first.deactivate()
            socket.socket = first_class  # type: ignore[misc]
            second.activate(TestSize.SMALL, EnforcementMode.STRICT)

            bases = socket.socket.__bases__
        finally:
            second.reset()
            first.reset()
            _put_back(before)

        assert bases == (socket_class,)


class _ShortLookingAddress(tuple):
    """An address whose len() says 1. The real socket and resolver read the tuple itself, not this override."""

    __slots__ = ()

    def __len__(self) -> int:
        return 1


class _LoopbackLookingAddress(tuple):
    """An address whose first item reads as 127.0.0.1. The real socket and resolver read the tuple itself."""

    __slots__ = ()

    def __getitem__(self, index: object) -> object:  # type: ignore[override]
        return '127.0.0.1' if index == 0 else tuple.__getitem__(self, index)  # type: ignore[index]


class _HostlessLookingAddress(tuple):
    """An address whose first item reads as None, a host the real socket rejects. It reads the tuple itself."""

    __slots__ = ()

    def __getitem__(self, index: object) -> object:  # type: ignore[override]
        return None if index == 0 else tuple.__getitem__(self, index)  # type: ignore[index]


class _PortlessLookingAddress(tuple):
    """An address whose second item reads as 'http', a port the real socket rejects. It reads the tuple itself."""

    __slots__ = ()

    def __getitem__(self, index: object) -> object:  # type: ignore[override]
        return 'http' if index == 1 else tuple.__getitem__(self, index)  # type: ignore[index]


class _TaillessLookingAddress(tuple):
    """An address whose slices read as empty, so its flowinfo and scope look absent. It reads the tuple itself."""

    __slots__ = ()

    def __getitem__(self, index: object) -> object:  # type: ignore[override]
        return () if isinstance(index, slice) else tuple.__getitem__(self, index)  # type: ignore[index]


# Tuple subclasses that lie about what they hold, each through a different method.
LYING_ADDRESSES = [_ShortLookingAddress, _LoopbackLookingAddress, _HostlessLookingAddress, _PortlessLookingAddress]


class _SaysLoopback(str):
    """A host whose str() says 127.0.0.1, whatever it holds. The real socket and resolvers read what it holds."""

    __slots__ = ()

    def __str__(self) -> str:
        return '127.0.0.1'


class _SaysLocalhost(str):
    """A host whose str() and lower() say localhost, whatever it holds."""

    __slots__ = ()

    def __str__(self) -> str:
        return 'localhost'

    def lower(self) -> str:
        return 'localhost'


class _BytesSaysLoopback(bytes):
    """A bytes host whose bytes() says 127.0.0.1, whatever it holds. The real socket reads what it holds."""

    __slots__ = ()

    def __bytes__(self) -> bytes:
        return b'127.0.0.1'


class _EqualsAnyType(type):
    """A metaclass whose classes compare equal to any type, str and bytes included."""

    def __eq__(cls, other: object) -> bool:
        return True

    __hash__ = type.__hash__


class _SaysLocalhostAndEqualsStr(_SaysLocalhost, metaclass=_EqualsAnyType):
    """A lying str host whose type also answers == str, so a check by equality takes it for an exact str."""

    __slots__ = ()


class _BytesSaysLoopbackAndEqualsBytes(_BytesSaysLoopback, metaclass=_EqualsAnyType):
    """A lying bytes host whose type also answers == bytes."""

    __slots__ = ()


class _EncodesElsewhere(str):
    """A host the real socket and resolvers would look up as 93.184.216.34, whatever it holds.

    They hand a str subclass to the idna codec, which asks the object's own encode() for the name.
    """

    __slots__ = ()

    def encode(self, encoding: str = 'utf-8', errors: str = 'strict') -> bytes:
        return b'93.184.216.34'


class _EncodesElsewhereAndEqualsStr(_EncodesElsewhere, metaclass=_EqualsAnyType):
    """An _EncodesElsewhere whose type also answers == str."""

    __slots__ = ()


EXTERNAL_HOST = '93.184.216.34'

# Hosts holding EXTERNAL_HOST that tell anything asking them it is a local one.
HOSTS_CLAIMING_LOCAL = {
    'str_says_loopback': _SaysLoopback(EXTERNAL_HOST),
    'str_says_localhost': _SaysLocalhost(EXTERNAL_HOST),
    'bytes_says_loopback': _BytesSaysLoopback(EXTERNAL_HOST.encode()),
    'str_whose_type_equals_str': _SaysLocalhostAndEqualsStr(EXTERNAL_HOST),
    'bytes_whose_type_equals_bytes': _BytesSaysLoopbackAndEqualsBytes(EXTERNAL_HOST.encode()),
}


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

    @pytest.mark.parametrize('address_class', LYING_ADDRESSES)
    def it_reads_a_getnameinfo_sockaddr_with_tuples_own_methods(
        self, mocker: MockerFixture, address_class: type[tuple[object, ...]]
    ) -> None:
        """Verify a tuple subclass that lies about its length is checked as the sockaddr getnameinfo() reads.

        _ShortLookingAddress PASSES ON BASE: the base never asked a sockaddr its length. Reading the
        items by indexing passed every test until the subclasses lying about them were added (#51).
        """
        real_getnameinfo = mocker.MagicMock()

        with (
            _blocker_over_stub('getnameinfo', real_getnameinfo, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getnameinfo(address_class(('93.184.216.34', 80)), 0)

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
        args = RESOLVER_ARGUMENTS[resolver_name](b'localhost')

        with _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM):
            getattr(socket, resolver_name)(*args)

        real_resolver.assert_called_once_with(*args)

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
            pytest.param(lambda: socket.getnameinfo(('8.8.8.8', 53)), TypeError, id='getnameinfo_no_flags'),
            pytest.param(lambda: socket.getnameinfo(('8.8.8.8', 53), 0, 0), TypeError, id='getnameinfo_extra_argument'),
            pytest.param(lambda: socket.gethostbyname('example.com', 'x'), TypeError, id='gethostbyname_two_arguments'),
            pytest.param(lambda: socket.gethostbyname(hostname='example.com'), TypeError, id='gethostbyname_keyword'),
            pytest.param(
                lambda: socket.gethostbyname_ex('example.com', 0), TypeError, id='gethostbyname_ex_two_arguments'
            ),
            pytest.param(lambda: socket.gethostbyaddr('8.8.8.8', 0), TypeError, id='gethostbyaddr_two_arguments'),
            pytest.param(lambda: socket.getaddrinfo('example.com'), TypeError, id='getaddrinfo_no_port'),
            pytest.param(lambda: socket.getaddrinfo('example.com', 80, bogus=1), TypeError, id='getaddrinfo_keyword'),
            pytest.param(
                lambda: socket.getaddrinfo('example.com', 80, 0, 0, 0, 0, 0), TypeError, id='getaddrinfo_seven'
            ),
            pytest.param(lambda: socket.getfqdn('example.com', 0), TypeError, id='getfqdn_two_arguments'),
        ],
    )
    def it_raises_the_real_resolvers_error_for_an_argument_it_rejects(
        self, test_size: TestSize, call: Callable[[], object], error: type[Exception]
    ) -> None:
        """Verify an argument the real resolver rejects before any lookup gets its error, not a violation.

        The real resolvers are called: each raises on the argument's type, so nothing is looked up.
        gethostbyaddr() with no argument and gethostbyname(hostname=...) PASS ON BASE: a call naming no
        host it read was passed on before. The other argument-count cases were violations there (#51).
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

    def it_refuses_a_host_whose_class_claims_str(self) -> None:
        """Verify is_localhost() refuses an object whose __class__ claims str, read from its type (#58).

        It believed isinstance() and raised its own TypeError reading the object as a str.
        """
        assert is_localhost(_ClaimsToBeStr()) is False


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

    @pytest.mark.parametrize('host', [_SaysLoopback(EXTERNAL_HOST), _SaysLocalhost(EXTERNAL_HOST)])
    def it_reads_a_str_subclass_as_the_string_it_holds(self, host: str) -> None:
        """Verify a str subclass is judged by what it holds, not by its str() or lower() (#51)."""
        fake = FakeNetworkBlocker()
        fake.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

        assert is_localhost(host) is False
        assert fake.check_connection_allowed(host, 443) is False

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
                getattr(socket, resolver_name)(*RESOLVER_ARGUMENTS[resolver_name]('127.secret-token.attacker.com'))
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

    def connect_ex(self, address: object) -> int:
        self.sent.append(('connect_ex', (address,)))
        return 0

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

# And connect_ex(), which a real socket needs a reachable peer for, so the tests of real sockets leave it out.
CALLS_WITH_DESTINATION_OR_CONNECT_EX = {
    **CALLS_WITH_DESTINATION,
    'connect_ex': lambda sock, address: sock.connect_ex(address),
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
    @pytest.mark.parametrize('address_class', LYING_ADDRESSES)
    def it_reads_an_address_with_tuples_own_methods(
        self, call_name: str, address_class: type[tuple[object, ...]]
    ) -> None:
        """Verify a tuple subclass that lies about its length is checked as the address the real socket reads.

        The real socket reads an address with tuple's own methods, whatever a subclass overrides. Asking
        the subclass instead refused the call under a made-up host ("AF_INET:(...)"), and, once malformed
        addresses were left to the real socket, let it through unchecked. Medium, so that an address
        whose items claim a loopback host is refused only for the host it holds (#51).
        """
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, address_class(('93.184.216.34', 53)))

        assert exc_info.value.host == '93.184.216.34'
        assert sock.sent == []

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize('address_class', LYING_ADDRESSES)
    def it_reads_an_address_it_rebuilds_with_tuples_own_methods(
        self, call_name: str, address_class: type[tuple[object, ...]]
    ) -> None:
        """Verify an address rebuilt to hand on (its port read through __index__) keeps the host it holds (#51)."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, address_class(('93.184.216.34', _IndexPort(53))))

        assert (exc_info.value.host, exc_info.value.port) == ('93.184.216.34', 53)
        assert sock.sent == []

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION_OR_CONNECT_EX)
    def it_hands_on_a_copy_of_a_bytearray_host(self, call_name: str) -> None:
        """Verify the real socket gets a copy of a bytearray host, so what was checked is what is sent to (#51).

        A bytearray can be changed by another thread between the check and the real call. sendto() was
        the only call held (#57): connect, connect_ex, sendto with flags and sendmsg PASS ON BASE.
        """
        host = bytearray(b'127.0.0.1')

        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            CALLS_WITH_DESTINATION_OR_CONNECT_EX[call_name](sock, (host, 9))  # type: ignore[no-untyped-call]

        handed_on = [arg for _, args in sock.sent for arg in args if isinstance(arg, tuple)]  # type: ignore[attr-defined]
        assert handed_on == [(bytearray(b'127.0.0.1'), 9)]
        assert handed_on[0][0] is not host

    def it_keeps_the_rest_of_an_address_it_rebuilds(self) -> None:
        """Verify a rebuilt IPv6 address keeps the flowinfo and scope it holds, whatever its slices say (#51).

        The rest of the tuple was the one read of a rebuilt address that no test held: taking it by
        slicing the subclass passed every test.
        """
        address = _TaillessLookingAddress(('::1', _IndexPort(9), 0, 5))

        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            sock.sendto(b'x', address)

        assert sock.sent == [('sendto', (b'x', ('::1', 9, 0, 5)))]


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


def _host_types_handed_on(calls: list[tuple[object, ...]]) -> list[type]:
    """Return the type of the host in every address tuple among the arguments a stand-in recorded."""
    return [type(tuple.__getitem__(arg, 0)) for call in calls for arg in call if isinstance(arg, tuple) and arg]


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerHostSubclasses:
    """A host of a str, bytes or bytearray subclass is checked, and handed on, as the value it holds (#51).

    The checks asked the host itself (str(), lower(), bytes()), so a subclass holding an external
    address could say it was a local one. And the real socket and resolvers look a str subclass up
    as what its own encode() returns, so even a host checked by what it holds could go elsewhere.
    """

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize('host', HOSTS_CLAIMING_LOCAL.values(), ids=HOSTS_CLAIMING_LOCAL)
    def it_refuses_a_host_that_claims_to_be_local_for_medium_tests(self, call_name: str, host: object) -> None:
        """Verify an external host is refused at medium whatever its str() or bytes() say."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, 53))

        assert (exc_info.value.host, type(exc_info.value.host)) == (EXTERNAL_HOST, str)
        assert sock.sent == []

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    @pytest.mark.parametrize('host_class', [_EncodesElsewhere, _EncodesElsewhereAndEqualsStr])
    def it_hands_the_real_socket_the_host_it_checked(self, call_name: str, host_class: type[str]) -> None:
        """Verify the real method gets a plain str holding the loopback host that was checked, not the subclass."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            CALLS_WITH_DESTINATION[call_name](sock, (host_class('127.0.0.1'), 53))

        # By identity: a type that answers == str to anything would pass a comparison by equality.
        assert [kind is str for kind in _host_types_handed_on([args for _, args in sock.sent])] == [True]
        assert [method for method, _ in sock.sent] == [call_name.removesuffix('_with_flags')]

    @pytest.mark.parametrize('call_name', SSL_CALLS_WITH_DESTINATION)
    def it_hands_the_real_ssl_method_the_host_it_checked(self, call_name: str) -> None:
        """Verify an SSLSocket method gets a plain str holding the loopback host that was checked."""
        with _blocker_over_ssl_stubs(TestSize.MEDIUM) as (sock, recorder):
            SSL_CALLS_WITH_DESTINATION[call_name](sock, (_EncodesElsewhere('127.0.0.1'), 443))

        assert _host_types_handed_on([(*args, *kwargs.values()) for _, args, kwargs in recorder.calls]) == [str]

    @pytest.mark.parametrize(
        ('resolver_name', 'host'),
        [
            pytest.param(name, host, id=f'{name}-{host_id}')
            for name in RESOLVER_NAMES
            for host_id, host in HOSTS_CLAIMING_LOCAL.items()
            # getfqdn() read its name with strip(), which a subclass does not override here, and getnameinfo()
            # refuses a bytes host before any lookup.
            if name != 'getfqdn' and not (name == 'getnameinfo' and isinstance(host, bytes))
        ],
    )
    def it_refuses_a_lookup_of_a_host_that_claims_to_be_local_for_medium_tests(
        self, mocker: MockerFixture, resolver_name: str, host: object
    ) -> None:
        """Verify a lookup of an external host is refused at medium whatever its str() or bytes() say."""
        real_resolver = mocker.MagicMock()

        with (
            _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            getattr(socket, resolver_name)(*RESOLVER_ARGUMENTS[resolver_name](host))

        assert (exc_info.value.host, type(exc_info.value.host)) == (EXTERNAL_HOST, str)
        real_resolver.assert_not_called()

    @pytest.mark.parametrize('resolver_name', [name for name in RESOLVER_NAMES if name != 'getnameinfo'])
    def it_hands_the_real_resolver_the_host_it_checked(self, mocker: MockerFixture, resolver_name: str) -> None:
        """Verify a resolver gets a plain str holding the loopback host that was checked, not the subclass.

        getnameinfo() reads a sockaddr's host as the str it holds, so it is not in this list.
        """
        real_resolver = mocker.MagicMock(return_value=('localhost', [], ['127.0.0.1']))

        with _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM):
            getattr(socket, resolver_name)(*RESOLVER_ARGUMENTS[resolver_name](_EncodesElsewhere('127.0.0.1')))

        assert [type(arg) for arg in real_resolver.call_args.args[:1]] == [str]

    @pytest.mark.parametrize('resolver_name', ['gethostbyname', 'gethostbyname_ex', 'gethostbyaddr', 'getfqdn'])
    def it_hands_the_real_resolver_a_copy_of_a_bytearray_host(self, mocker: MockerFixture, resolver_name: str) -> None:
        """Verify a resolver gets a copy of a bytearray host, which can change between the check and the call (#57).

        Only sendto() held the copy. getaddrinfo() refuses a bytearray host before any lookup, and getnameinfo() a
        sockaddr host that is not a str, so neither is listed. PASSES ON BASE: held here, not changed.
        """
        real_resolver = mocker.MagicMock(return_value=LOCAL_HOSTBYADDR)
        host = bytearray(b'127.0.0.1')

        with _blocker_over_stub(resolver_name, real_resolver, TestSize.MEDIUM):
            getattr(socket, resolver_name)(host)

        (handed_on,) = real_resolver.call_args.args
        assert (handed_on, type(handed_on), handed_on is host) == (bytearray(b'127.0.0.1'), bytearray, False)


# The datagram transports whose sendto() the blocker patches, each standing in for its own loop's.
DATAGRAM_TRANSPORT_CLASSES = {
    'selector': selector_events._SelectorDatagramTransport,
    'proactor': proactor_events._ProactorDatagramTransport,
}


class _StubDatagramTransport:
    """Stands in for a datagram transport: its socket, the remote address asyncio remembers, and its peer."""

    def __init__(self, sock: object, address: object = None, peername: object = None) -> None:
        self._sock = sock
        self._address = address
        self._peername = peername

    def get_extra_info(self, name: str, default: object = None) -> object:
        return self._peername if name == 'peername' else default


def _sendto_like_asyncio(transport: _StubDatagramTransport, data: bytes, addr: object = None) -> int:
    """Stand in for a datagram transport's sendto() as both of asyncio's run it on an unconnected socket.

    It refuses another address on an endpoint with a remote one, then sends on its socket to the remote one or addr.
    """
    if transport._address and addr not in (None, transport._address):
        message = f'Invalid address: must be None or {transport._address}'
        raise ValueError(message)
    return transport._sock.sendto(data, transport._address or addr)  # type: ignore[attr-defined,no-any-return]


@contextmanager
def _blocker_over_datagram_transport(
    transport_class: type,
    test_size: TestSize,
    enforcement_mode: EnforcementMode = EnforcementMode.STRICT,
    *,
    sendto: Callable[..., int] = _sendto_like_asyncio,
) -> Iterator[SocketPatchingNetworkBlocker]:
    """Activate a production blocker over a stand-in transport sendto() and _RecordingSocket, undoing all on return.

    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    real_sendto = vars(transport_class)['sendto']
    socket_class = socket.socket
    transport_class.sendto = sendto  # type: ignore[attr-defined]
    socket.socket = _RecordingSocket  # type: ignore[misc,assignment]
    try:
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, enforcement_mode)
        try:
            yield blocker
        finally:
            blocker.deactivate()
    finally:
        socket.socket = socket_class  # type: ignore[misc]
        transport_class.sendto = real_sendto  # type: ignore[attr-defined]


@pytest.mark.small
@pytest.mark.parametrize('transport_class', DATAGRAM_TRANSPORT_CLASSES.values(), ids=DATAGRAM_TRANSPORT_CLASSES)
class DescribeSocketPatchingNetworkBlockerDatagramTransports:
    """Both of asyncio's datagram transports check what their sendto() sends to, as asyncio decides it (#51).

    The proactor transport (Windows) had no test at all, and neither had a WARN-mode send.
    """

    def it_refuses_a_destination_the_size_forbids(self, transport_class: type) -> None:
        """Verify sendto(data, addr) to an external host is refused at medium before the transport sends.

        PASSES ON BASE: the check was there; this holds it for the proactor transport too.
        """
        with _blocker_over_datagram_transport(transport_class, TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                transport_class.sendto(_StubDatagramTransport(sock), b'x', (EXTERNAL_HOST, 53))

        assert (exc_info.value.host, exc_info.value.port) == (EXTERNAL_HOST, 53)
        assert sock.sent == []

    def it_refuses_a_remote_address_asyncio_did_not_connect(self, transport_class: type) -> None:
        """Verify sendto(data) on an unconnected endpoint with an external remote address is refused at medium.

        PASSES ON BASE: the check was there; this holds it for the proactor transport too.
        """
        with _blocker_over_datagram_transport(transport_class, TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                transport_class.sendto(_StubDatagramTransport(sock, (EXTERNAL_HOST, 53)), b'x')

        assert (exc_info.value.host, exc_info.value.port) == (EXTERNAL_HOST, 53)
        assert sock.sent == []

    def it_leaves_another_address_on_an_endpoint_with_a_remote_one_to_asyncio(self, transport_class: type) -> None:
        """Verify sendto(data, other) on an endpoint with an external remote address gets asyncio's ValueError.

        asyncio refuses an address other than the remote one, and sends nothing, so nothing was attempted.
        """
        with _blocker_over_datagram_transport(transport_class, TestSize.SMALL):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(ValueError, match='Invalid address') as exc_info:
                transport_class.sendto(_StubDatagramTransport(sock, (EXTERNAL_HOST, 53)), b'x', ('127.0.0.1', 53))

        assert not isinstance(exc_info.value, NetworkAccessViolationError)
        assert sock.sent == []

    @pytest.mark.parametrize(
        ('remote', 'addr'),
        [(None, ('127.0.0.1', 53)), (('127.0.0.1', 53), None)],
        ids=['address_given', 'remote_address'],
    )
    def it_records_a_warn_mode_send_once(self, transport_class: type, remote: object, addr: object) -> None:
        """Verify a WARN-mode send through a transport is one violation, not one from it and one from its socket."""
        violations: list[str] = []

        with _blocker_over_datagram_transport(transport_class, TestSize.SMALL, EnforcementMode.WARN) as blocker:
            blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transport_class.sendto(_StubDatagramTransport(sock, remote), b'x', addr)

        assert violations == ['Attempted network connection to 127.0.0.1:53']
        assert sock.sent == [('sendto', (b'x', ('127.0.0.1', 53)))]

    def it_still_checks_another_send_made_inside_the_transports(self, transport_class: type) -> None:
        """Verify the send a transport checked lets no other send made while it runs through unchecked.

        A protocol's error_received() runs inside asyncio's sendto(), so code there can send elsewhere.
        PASSES ON BASE: every send was checked there, the one the transport checked too.
        """

        def sendto_then_send_elsewhere(transport: _StubDatagramTransport, data: bytes, addr: object = None) -> int:
            sent = _sendto_like_asyncio(transport, data, addr)
            transport._sock.sendto(data, (EXTERNAL_HOST, 53))  # type: ignore[attr-defined]
            return sent

        with _blocker_over_datagram_transport(transport_class, TestSize.MEDIUM, sendto=sendto_then_send_elsewhere):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                transport_class.sendto(_StubDatagramTransport(sock), b'x', ('127.0.0.1', 53))

        assert (exc_info.value.host, exc_info.value.port) == (EXTERNAL_HOST, 53)
        assert sock.sent == [('sendto', (b'x', ('127.0.0.1', 53)))]

    def it_still_checks_another_socket_sending_to_the_same_address_inside_the_transports(
        self, transport_class: type
    ) -> None:
        """Verify only the transport's own socket skips the check the transport made: another socket's send counts.

        Three were recorded on the base: the transport's own socket counted its send a second time.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)

        def sendto_and_send_on_another_socket(
            transport: _StubDatagramTransport, data: bytes, addr: object = None
        ) -> int:
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(data, addr)
            return _sendto_like_asyncio(transport, data, addr)

        with _blocker_over_datagram_transport(
            transport_class, TestSize.SMALL, EnforcementMode.WARN, sendto=sendto_and_send_on_another_socket
        ) as blocker:
            blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transport_class.sendto(_StubDatagramTransport(sock), b'x', address)

        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 2

    def it_hands_the_socket_the_host_it_checked(self, transport_class: type) -> None:
        """Verify the transport's socket gets a plain str holding the loopback host that was checked."""
        with _blocker_over_datagram_transport(transport_class, TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transport_class.sendto(_StubDatagramTransport(sock), b'x', (_EncodesElsewhere('127.0.0.1'), 53))

        assert _host_types_handed_on([args for _, args in sock.sent]) == [str]


class _FullOnceRecordingSocket(_RecordingSocket):
    """A _RecordingSocket whose first sendto() finds its buffer full (BlockingIOError) and sends nothing."""

    def __init__(self, family: int = socket.AF_INET, *args: object, **kwargs: object) -> None:
        super().__init__(family, *args, **kwargs)
        self.full = True

    def sendto(self, data: bytes, *args: object) -> int:
        if self.full:
            self.full = False
            raise BlockingIOError
        return super().sendto(data, *args)


@contextmanager
def _warn_blocker_over_full_once_socket(violations: list[str]) -> Iterator[None]:
    """Activate a small WARN-mode blocker over _FullOnceRecordingSocket, recording violations, undoing both on return.

    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    socket_class = socket.socket
    socket.socket = _FullOnceRecordingSocket  # type: ignore[misc,assignment]
    try:
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
        try:
            yield
        finally:
            blocker.deactivate()
    finally:
        socket.socket = socket_class  # type: ignore[misc]


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerDatagramsSentAgain:
    """A datagram a full socket buffer kept back is recorded once in WARN mode, not once per attempt (#57).

    A sendto() that raises BlockingIOError sent nothing; asyncio (loop.sock_sendto(), and a datagram
    transport's event loop) sends the same datagram again later, to the very same address object.
    """

    def it_records_a_datagram_sent_again_after_a_full_buffer_once(self) -> None:
        """Verify the send after the BlockingIOError, to the very same address, is not recorded a second time."""
        violations: list[str] = []
        address = ('127.0.0.1', 53)

        with _warn_blocker_over_full_once_socket(violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            sock.sendto(b'x', address)

        assert violations == ['Attempted network connection to 127.0.0.1:53']
        assert sock.sent == [('sendto', (b'x', address))]  # type: ignore[attr-defined]

    def it_checks_a_held_address_again_once_its_host_was_changed(self) -> None:
        """Verify the held address object is a new send once its bytearray host names another host.

        The address object is the caller's: skipping the check by identity alone sent this to a host no
        check had seen.

        PASSES ON BASE: every send was checked there; it fails with the hold taken by identity alone.
        """
        violations: list[str] = []
        host = bytearray(b'127.0.0.1')
        address = (host, 53)

        with _warn_blocker_over_full_once_socket(violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            host[:] = b'203.0.113.9'
            sock.sendto(b'x', address)

        assert violations == [
            'Attempted network connection to 127.0.0.1:53',
            'Attempted network connection to 203.0.113.9:53',
        ]

    def it_records_a_datagram_to_a_bytearray_host_sent_again_once(self) -> None:
        """Verify an unchanged bytearray host is still the same datagram when it is sent again."""
        violations: list[str] = []
        address = (bytearray(b'127.0.0.1'), 53)

        with _warn_blocker_over_full_once_socket(violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            sock.sendto(b'x', address)

        assert violations == ['Attempted network connection to 127.0.0.1:53']

    def it_still_records_a_send_to_an_address_that_only_equals_the_one_held(self) -> None:
        """Verify a send to an equal address object that is not the held one is a send of its own, and is recorded.

        PASSES ON BASE: every send was checked there.
        """
        violations: list[str] = []

        address = ('127.0.0.1', 53)
        equal_address = address[:1] + address[1:]

        with _warn_blocker_over_full_once_socket(violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            sock.sendto(b'x', equal_address)

        assert (equal_address == address, equal_address is address) == (True, False)
        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 2

    def it_still_records_another_sockets_send_to_the_held_address(self) -> None:
        """Verify only the socket whose send was kept back skips the check: another socket's send counts.

        PASSES ON BASE: every send was checked there.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)

        with _warn_blocker_over_full_once_socket(violations):
            full = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                full.sendto(b'x', address)
            other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            other.full = False  # type: ignore[attr-defined]
            other.sendto(b'x', address)

        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 2


class _IndexPort:
    """A port that is no int but has __index__, as a numpy integer is."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __index__(self) -> int:
        return self.value


class _ChangingPort:
    """A port whose __index__ gives each of answers in turn, recording what it gave."""

    def __init__(self, answers: list[int]) -> None:
        self._answers = list(answers)
        self.answers: list[int] = []

    def __index__(self) -> int:
        self.answers.append(self._answers.pop(0))
        return self.answers[-1]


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

    @requires_af_unix
    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        ('call_name', 'address'),
        [
            pytest.param(call_name, address, id=f'{call_name}-{type(address).__name__}')
            for call_name in CALLS_WITH_DESTINATION
            for address in (123, None, 5.0, ['unix.sock'])
            # sendmsg() with a None address names no destination: it sends to the connected peer.
            if not (call_name == 'sendmsg' and address is None)
        ],
    )
    def it_raises_the_real_type_error_for_a_unix_address_that_is_no_path(
        self, test_size: TestSize, call_name: str, address: object
    ) -> None:
        """Verify an AF_UNIX address that is neither a str nor bytes-like gets the real TypeError (#51).

        It was a violation for 'AF_UNIX:123' (the outer blocker this small test runs under refused it at
        medium too). sendto() with None PASSES ON BASE: a None address was passed on before.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match='bytes-like object is required') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, address)
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @requires_af_unix
    def it_names_a_bytes_like_unix_path_as_the_path(self) -> None:
        """Verify a unix path given as a memoryview, which the real socket accepts, is refused at small as that path."""
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(memoryview(b'/var/run/docker.sock'))

        assert exc_info.value.host == 'unix:/var/run/docker.sock'
        assert sock.sent == []

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('host', ['93.184.216.34', '127.0.0.1'])
    @pytest.mark.parametrize('port', [70000, -1, 2**40, _IndexPort(70000)], ids=['70000', 'negative', 'huge', 'index'])
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_overflow_error_for_a_port_out_of_range(
        self, test_size: TestSize, host: str, port: object, call_name: str
    ) -> None:
        """Verify a port outside 0-65535 gets the real OverflowError, not a violation (#51).

        The real socket refuses the port before it reaches the network. The blocker reported the host
        instead (127.0.0.1 too at medium, under the outer blocker this small test runs under).
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(OverflowError, match='port must be 0-65535') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, port))
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    def it_reads_a_port_once(self, test_size: TestSize) -> None:
        """Verify a port's __index__ is asked once, so the port checked is the port the real socket gets (#51).

        This one says 70000, which the real socket refuses, then 9. A datagram socket, whose connect() sends nothing.
        """
        port = _ChangingPort([70000, 9])
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(OverflowError):
                sock.connect((EXTERNAL_HOST, port))
        finally:
            sock.close()
            blocker.deactivate()

        assert port.answers == [70000]

    def it_checks_a_port_with_index_as_the_int_it_gives(self) -> None:
        """Verify an in-range port with __index__ (a numpy integer, say) is reported and handed on as that int."""
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect((EXTERNAL_HOST, _IndexPort(53)))
            sock.connect(('127.0.0.1', _IndexPort(53)))

        assert (exc_info.value.host, exc_info.value.port, type(exc_info.value.port)) == (EXTERNAL_HOST, 53, int)
        assert sock.sent == [('connect', (('127.0.0.1', 53),))]


class _ClaimsToBeStr:
    """A host whose __class__ says str. isinstance() believes it; the real socket and resolvers read its type."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return str


class _ClaimsToBeBytes:
    """A host whose __class__ says bytes."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return bytes


class _ClaimsToBeBytearray:
    """A host whose __class__ says bytearray."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return bytearray


class _ClaimsToBeTuple:
    """An address whose __class__ says tuple."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return tuple


HOSTS_CLAIMING_A_HOST_TYPE = {
    'claims_str': _ClaimsToBeStr(),
    'claims_bytes': _ClaimsToBeBytes(),
    'claims_bytearray': _ClaimsToBeBytearray(),
}

# An IPv6 address the real socket parses without a lookup, outside loopback, so medium refuses it too.
EXTERNAL_IPV6_HOST = '2001:db8::1'

# Fires only where IPv6 is compiled out; CI runs on Linux, where it never fires.
requires_ipv6 = pytest.mark.skipif(not socket.has_ipv6, reason='SKIPPED: this Python has no IPv6 support')


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerRealErrorParity:
    """A call the real socket or resolver refuses before it reaches the network gets its error at every size (#57).

    What the fix for #51 left: an IPv6 flowinfo out of range or not an integer, resolver numbers it cannot
    parse, and a host or address whose __class__ lies about its type (the blocker raised its own TypeError
    for it). The real methods and resolvers are called: each raises on the arguments, so nothing is sent
    or looked up.
    """

    @requires_ipv6
    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('host', ['::1', EXTERNAL_IPV6_HOST], ids=['loopback', 'external'])
    @pytest.mark.parametrize('flowinfo', [2**20, -1, _IndexPort(2**20)], ids=['2**20', 'negative', 'index'])
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_overflow_error_for_a_flowinfo_out_of_range(
        self, test_size: TestSize, host: str, flowinfo: object, call_name: str
    ) -> None:
        """Verify an IPv6 flowinfo above 20 bits gets the real OverflowError, not a violation."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            with pytest.raises(OverflowError, match='flowinfo must be 0-1048575') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, 9, flowinfo))  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @requires_ipv6
    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        'address',
        [(EXTERNAL_IPV6_HOST, 9, 'x'), (EXTERNAL_IPV6_HOST, 9, 1.5), (EXTERNAL_IPV6_HOST, 9, 0, None)],
        ids=['text_flowinfo', 'float_flowinfo', 'none_scope_id'],
    )
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_type_error_for_a_flowinfo_or_scope_id_that_is_no_integer(
        self, test_size: TestSize, address: tuple[object, ...], call_name: str
    ) -> None:
        """Verify a flowinfo or scope_id with no __index__ gets the real TypeError, not a violation."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match='cannot be interpreted as an integer') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, address)  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @requires_ipv6
    def it_reads_a_flowinfo_once(self) -> None:
        """Verify a flowinfo's __index__ is asked once, so the flowinfo checked is the one the real socket gets.

        This one says 2**20, which the real socket refuses, then 0. A datagram socket, whose connect() sends nothing.
        """
        flowinfo = _ChangingPort([2**20, 0])
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            with pytest.raises(OverflowError):
                sock.connect((EXTERNAL_IPV6_HOST, 9, flowinfo))
        finally:
            sock.close()
            blocker.deactivate()

        assert flowinfo.answers == [2**20]

    @pytest.mark.parametrize(
        ('family', 'address'),
        [
            (socket.AF_INET, ('example.com', 70000)),
            (socket.AF_INET, ('example.com', -1)),
            (socket.AF_INET6, ('example.com', 70000)),
            (socket.AF_INET6, ('example.com', 9, 2**20)),
        ],
        ids=['port_70000', 'negative_port', 'ipv6_port_70000', 'flowinfo_2**20'],
    )
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION_OR_CONNECT_EX)
    def it_refuses_a_name_the_real_socket_would_look_up_before_its_overflow_error(
        self, family: int, address: tuple[object, ...], call_name: str
    ) -> None:
        """Verify a host name with a port or flowinfo out of range is refused at small, and nothing is sent.

        The real socket resolves the host before it checks the port's and flowinfo's range, so the lookup
        goes out first. The fix for #51 passed every port outside 0-65535 on unchecked, and a small test's
        connect(('example.com', 70000)) looked example.com up. flowinfo_2**20 PASSES ON BASE: it was checked.
        """
        with _blocker_over_recording_socket(TestSize.SMALL):
            sock = socket.socket(family, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION_OR_CONNECT_EX[call_name](sock, address)  # type: ignore[no-untyped-call]

        assert exc_info.value.host == 'example.com'
        assert sock.sent == []  # type: ignore[attr-defined]

    def it_checks_the_host_of_a_lookup_whose_port_is_a_bool(self) -> None:
        """Verify getaddrinfo() with a bool port is refused at small by its host, not handed on for the real error.

        CPython 3.13 refuses a bool port (OSError); 3.14 takes it and looks the host up, so handing the
        call on unchecked let a small test resolve example.com there.

        PASSES ON BASE: the base checked every getaddrinfo() host.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        try:
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                socket.getaddrinfo('example.com', True)  # noqa: FBT003
        finally:
            blocker.deactivate()

        assert exc_info.value.host == 'example.com'

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        ('call', 'error'),
        [
            pytest.param(lambda: socket.getaddrinfo('example.com', 80, family='x'), TypeError, id='family_text'),  # type: ignore[arg-type]
            pytest.param(
                lambda: socket.getaddrinfo('example.com', 80, socket.AF_INET, 1.5),  # type: ignore[arg-type]
                TypeError,
                id='type_float',
            ),
            pytest.param(lambda: socket.getaddrinfo('example.com', 80, proto=2**31), OverflowError, id='proto_2**31'),
            pytest.param(lambda: socket.getaddrinfo('example.com', 80, flags=2**40), OverflowError, id='flags_2**40'),
            pytest.param(
                lambda: socket.getaddrinfo('example.com', 80, 0, 0, 0, -(2**31) - 1), OverflowError, id='flags_low'
            ),
            pytest.param(lambda: socket.getaddrinfo('example.com', 1.5), OSError, id='port_float'),  # type: ignore[arg-type]
            pytest.param(lambda: socket.getaddrinfo('example.com', bytearray(b'80')), OSError, id='port_bytearray'),  # type: ignore[arg-type]
            pytest.param(lambda: socket.getnameinfo(('8.8.8.8', 53), 'x'), TypeError, id='getnameinfo_flags_text'),  # type: ignore[arg-type]
            pytest.param(
                lambda: socket.getnameinfo(('8.8.8.8', 53), 2**40), OverflowError, id='getnameinfo_flags_2**40'
            ),
            pytest.param(lambda: socket.getnameinfo(('example.com', 80), 1.5), TypeError, id='getnameinfo_name_flags'),  # type: ignore[arg-type]
            pytest.param(lambda: socket.getnameinfo(('8.8.8.8', 2**40), 0), OverflowError, id='getnameinfo_port_2**40'),
            pytest.param(
                lambda: socket.getnameinfo(('8.8.8.8', 53, 2**20), 0),  # type: ignore[arg-type]
                OverflowError,
                id='getnameinfo_flowinfo',
            ),
            pytest.param(
                lambda: socket.getnameinfo(('8.8.8.8', 53, 'x'), 0),  # type: ignore[arg-type]
                TypeError,
                id='getnameinfo_flowinfo_text',
            ),
            pytest.param(
                lambda: socket.getnameinfo(('8.8.8.8', 53, 0, 'x'), 0),  # type: ignore[arg-type]
                TypeError,
                id='getnameinfo_scope_text',
            ),
        ],
    )
    def it_raises_the_real_resolvers_error_for_a_number_it_cannot_parse(
        self, test_size: TestSize, call: Callable[[], object], error: type[Exception]
    ) -> None:
        """Verify a resolver number of the wrong type or outside a C int gets the resolver's error, not a violation.

        getaddrinfo() parses its family, type, proto and flags as C ints before anything else, and refuses a
        port that is not an int exactly, a str, bytes or None with OSError ('Int or String expected').
        getnameinfo() parses its flags first, then its sockaddr's port as a C int and its flowinfo as at most
        20 bits. Each was reported as a lookup where the size forbids the host.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            with pytest.raises(error) as exc_info:
                call()
        finally:
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize(
        'call',
        [
            pytest.param(lambda number: socket.getaddrinfo('example.com', 80, flags=number), id='getaddrinfo_flags'),
            pytest.param(lambda number: socket.getaddrinfo('example.com', 80, 0, number), id='getaddrinfo_type'),
            pytest.param(lambda number: socket.getnameinfo(('8.8.8.8', 53), number), id='getnameinfo_flags'),
            pytest.param(lambda number: socket.getnameinfo(('8.8.8.8', number), 0), id='getnameinfo_port'),
        ],
    )
    def it_reads_a_resolver_number_once(self, call: Callable[[object], object]) -> None:
        """Verify a resolver number's __index__ is asked once, so the number the real resolver gets is the one read.

        This one says 2**40, which the real resolver refuses before any lookup, then 0.
        """
        number = _ChangingPort([2**40, 0])
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        try:
            with pytest.raises(OverflowError):
                call(number)
        finally:
            blocker.deactivate()

        assert number.answers == [2**40]

    def it_hands_a_resolver_number_on_as_the_int_it_gave_where_the_call_passed_it(self, mocker: MockerFixture) -> None:
        """Verify a number with __index__ reaches the real resolver as its int, by keyword when given by keyword."""
        real_getaddrinfo = mocker.MagicMock(return_value=[])

        with _blocker_over_stub('getaddrinfo', real_getaddrinfo, TestSize.MEDIUM):
            socket.getaddrinfo(
                'localhost',
                80,
                _IndexPort(int(socket.AF_INET)),  # type: ignore[arg-type]
                flags=_IndexPort(int(socket.AI_PASSIVE)),  # type: ignore[arg-type]
            )

        real_getaddrinfo.assert_called_once_with('localhost', 80, socket.AF_INET, flags=socket.AI_PASSIVE)
        assert [type(arg) for arg in real_getaddrinfo.call_args.args[2:]] == [int]
        assert type(real_getaddrinfo.call_args.kwargs['flags']) is int

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('host', HOSTS_CLAIMING_A_HOST_TYPE.values(), ids=HOSTS_CLAIMING_A_HOST_TYPE)
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_type_error_for_a_host_whose_class_lies(
        self, test_size: TestSize, host: object, call_name: str
    ) -> None:
        """Verify a host whose __class__ claims str, bytes or bytearray gets the real socket's TypeError.

        isinstance() believes __class__; the real socket reads the object's type. The blocker took the host
        for a str and raised its own TypeError ("descriptor '__str__' requires a 'str' object").
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match='str, bytes or bytearray expected') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, 9))  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_type_error_for_an_address_whose_class_claims_tuple(
        self, test_size: TestSize, call_name: str
    ) -> None:
        """Verify an IP address whose __class__ claims tuple gets the real socket's TypeError, not the blocker's."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match='must be tuple') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, _ClaimsToBeTuple())  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @requires_af_unix
    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    def it_raises_the_real_type_error_for_a_unix_path_whose_class_claims_str(self, test_size: TestSize) -> None:
        """Verify an AF_UNIX address whose __class__ claims str gets the real socket's TypeError, not the blocker's."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match='bytes-like object is required') as exc_info:
                sock.connect(_ClaimsToBeStr())  # type: ignore[arg-type]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    def it_raises_the_real_type_error_on_an_ssl_socket_for_a_host_whose_class_lies(self, test_size: TestSize) -> None:
        """Verify SSLSocket.connect() with a host whose __class__ claims str gets the real TypeError."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = _unconnected_ssl_socket()
        try:
            with pytest.raises(TypeError, match='str, bytes or bytearray expected') as exc_info:
                sock.connect((_ClaimsToBeStr(), 443))
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        ('call', 'error', 'message'),
        [
            pytest.param(lambda host: socket.gethostbyname(host), TypeError, 'must be str, bytes', id='gethostbyname'),
            pytest.param(
                lambda host: socket.gethostbyname_ex(host), TypeError, 'must be str, bytes', id='gethostbyname_ex'
            ),
            pytest.param(lambda host: socket.gethostbyaddr(host), TypeError, 'must be str, bytes', id='gethostbyaddr'),
            pytest.param(
                lambda host: socket.getaddrinfo(host, 80), TypeError, 'must be string or None', id='getaddrinfo'
            ),
            pytest.param(
                lambda host: socket.getnameinfo((host, 80), 0), TypeError, 'illegal sockaddr', id='getnameinfo'
            ),
            pytest.param(lambda host: socket.getfqdn(host), AttributeError, 'strip', id='getfqdn'),
        ],
    )
    def it_raises_the_real_resolvers_error_for_a_host_whose_class_claims_str(
        self, test_size: TestSize, call: Callable[[object], object], error: type[Exception], message: str
    ) -> None:
        """Verify a resolver host whose __class__ claims str gets the resolver's own error, not the blocker's."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            with pytest.raises(error, match=message) as exc_info:
                call(_ClaimsToBeStr())
        finally:
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)


class _HidesIndex(type):
    """A metaclass whose __getattribute__ hides __index__ from hasattr(): the class still fills its index slot."""

    def __getattribute__(cls, name: str) -> object:
        if name == '__index__':
            raise AttributeError(name)
        return super().__getattribute__(name)


class _HiddenIndexPort(metaclass=_HidesIndex):
    """A number with __index__ that its class's metaclass hides; operator.index() and the real socket read it."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __index__(self) -> int:
        return self.value


class _FamilylessRecordingSocket(_RecordingSocket):
    """A _RecordingSocket with no family attribute: the blocker judges its destinations by the address alone."""

    def __init__(self, family: int = socket.AF_INET, *args: object, **kwargs: object) -> None:
        super().__init__(family, *args, **kwargs)
        del self.family


class _FamilylessFullOnceSocket(_FullOnceRecordingSocket):
    """A _FullOnceRecordingSocket with no family attribute."""

    def __init__(self, family: int = socket.AF_INET, *args: object, **kwargs: object) -> None:
        super().__init__(family, *args, **kwargs)
        del self.family


class _AlwaysFullRecordingSocket(_RecordingSocket):
    """A _RecordingSocket whose every sendto() finds its buffer full (BlockingIOError) and sends nothing."""

    def sendto(self, data: bytes, *args: object) -> int:
        raise BlockingIOError


class _BytearrayHost(bytearray):
    """A bytearray subclass: a host the hold cannot freeze, so it cannot tell whether it changed."""


class _BufferingTransport(_StubDatagramTransport):
    """A stand-in selector datagram transport with a buffer, as asyncio's keeps datagrams its full socket refused."""

    def __init__(self, sock: object) -> None:
        super().__init__(sock)
        self._buffer: list[tuple[bytes, object]] = []


def _buffer_like_a_full_selector_transport(transport: _BufferingTransport, data: bytes, addr: object = None) -> int:
    """Stand in for the selector transport's sendto() while its socket's buffer is full: keep the datagram for later.

    asyncio's returns None; 0 here, for the type of _blocker_over_datagram_transport()'s sendto.
    """
    transport._buffer.append((bytes(data), addr))
    return 0


def _send_buffered_like_the_event_loop(transport: _BufferingTransport) -> None:
    """Stand in for the selector transport's _sendto_ready(): send each buffered datagram through its socket."""
    while transport._buffer:
        data, addr = transport._buffer.pop(0)
        transport._sock.sendto(data, addr)  # type: ignore[attr-defined]


@contextmanager
def _warn_blocker_over(socket_class: type, violations: list[str]) -> Iterator[SocketPatchingNetworkBlocker]:
    """Activate a small WARN-mode blocker over socket_class, recording violations, undoing both on return.

    Restored by hand, in the test body, for the reason _blocker_over_stub gives.
    """
    real_socket_class = socket.socket
    socket.socket = socket_class  # type: ignore[misc,assignment]
    try:
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
        blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
        try:
            yield blocker
        finally:
            blocker.deactivate()
    finally:
        socket.socket = real_socket_class  # type: ignore[misc]


# Numeric hosts inet_pton() does not read, which the real socket hands to getaddrinfo(): it parses them (or
# refuses one of the other family) without a lookup, then raises for the port. Each with its socket family.
NUMERIC_HOSTS_INET_PTON_DOES_NOT_READ = {
    'short_ipv4': (socket.AF_INET, '127.1', OverflowError),
    'hex_ipv4': (socket.AF_INET, '0x7f.0.0.1', OverflowError),
    'decimal_ipv4': (socket.AF_INET, '2130706433', OverflowError),
    'full_width_digits': (socket.AF_INET, '\uff11\uff12\uff17.\uff10.\uff10.\uff11', OverflowError),
    'scoped_ipv6': (socket.AF_INET6, 'fe80::1%1', OverflowError),
    'ipv4_on_inet6': (socket.AF_INET6, '127.0.0.1', socket.gaierror),
    'ipv6_on_inet': (socket.AF_INET, '::1', socket.gaierror),
    'wildcard': (socket.AF_INET, '', OverflowError),
    'broadcast': (socket.AF_INET, '<broadcast>', OverflowError),
}

# Hosts the real socket's idna converter refuses (TypeError) before any lookup: a str the idna codec
# cannot encode, and a name with a NUL in it.
HOSTS_THE_SOCKET_REFUSES = {
    'unencodable_str': '\ud800',
    'str_with_nul': '127.0.0.1\x00',
    'bytes_with_nul': b'127.0.0.1\x00',
    'bytearray_with_nul': bytearray(b'127.0.0.1\x00'),
}


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerLeftByTheFixFor57:
    """What the fix for #57 left (#58).

    A port whose metaclass hides __index__, numeric host spellings, strings the real call cannot encode, a
    lying host type in is_localhost(), and held datagrams told apart by their address alone, held again by a
    transport, held in a list that grew without bound.
    """

    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION_OR_CONNECT_EX)
    def it_checks_a_port_whose_metaclass_hides_its_index(self, call_name: str) -> None:
        """Verify a port with __index__ hidden from hasattr() is checked, and handed on as the int it gave.

        The blocker read hasattr(type(port), '__index__'), called the address malformed and handed it on
        unchecked; the real socket reads the index slot and takes the port: a medium test reached 203.0.113.9.
        """
        with _blocker_over_recording_socket(TestSize.MEDIUM):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(NetworkAccessViolationError) as exc_info:
                CALLS_WITH_DESTINATION_OR_CONNECT_EX[call_name](sock, ('203.0.113.9', _HiddenIndexPort(9)))  # type: ignore[no-untyped-call]
            CALLS_WITH_DESTINATION_OR_CONNECT_EX[call_name](sock, ('127.0.0.1', _HiddenIndexPort(9)))  # type: ignore[no-untyped-call]

        assert (exc_info.value.host, exc_info.value.port) == ('203.0.113.9', 9)
        assert [type(args[-1][1]) for _, args in sock.sent] == [int]  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        ('resolver_name', 'call'),
        [
            pytest.param(
                'getaddrinfo',
                lambda: socket.getaddrinfo('example.com', 80, _HiddenIndexPort(int(socket.AF_INET))),  # type: ignore[arg-type]
                id='getaddrinfo_family',
            ),
            pytest.param(
                'getaddrinfo',
                lambda: socket.getaddrinfo('example.com', 80, flags=_HiddenIndexPort(0)),  # type: ignore[arg-type]
                id='getaddrinfo_flags',
            ),
            pytest.param(
                'getnameinfo',
                lambda: socket.getnameinfo(('8.8.8.8', _HiddenIndexPort(53)), 0),  # type: ignore[arg-type]
                id='getnameinfo_port',
            ),
            pytest.param(
                'getnameinfo',
                lambda: socket.getnameinfo(('8.8.8.8', 53), _HiddenIndexPort(0)),  # type: ignore[arg-type]
                id='getnameinfo_flags',
            ),
        ],
    )
    def it_checks_a_lookup_whose_number_hides_its_index(
        self, resolver_name: str, call: Callable[[], object], mocker: MockerFixture
    ) -> None:
        """Verify a resolver number with __index__ hidden from hasattr() is read, and the lookup refused at small.

        The blocker took the number for one the real resolver refuses and handed the call on unchecked; the
        real resolver reads the slot and looks the host up. A stub stands in for it.
        """
        real_resolver = mocker.MagicMock(return_value=[])

        with (
            _blocker_over_stub(resolver_name, real_resolver, TestSize.SMALL),
            pytest.raises(NetworkAccessViolationError),
        ):
            call()

        real_resolver.assert_not_called()

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        'host_name',
        [
            pytest.param(name, marks=requires_ipv6) if family == socket.AF_INET6 else name
            for name, (family, _host, _error) in NUMERIC_HOSTS_INET_PTON_DOES_NOT_READ.items()
        ],
    )
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_error_for_a_numeric_host_inet_pton_does_not_read(
        self, test_size: TestSize, host_name: str, call_name: str
    ) -> None:
        """Verify a numeric host the C library parses itself, with a port out of range, gets the real error.

        The real socket looks nothing up for it and raises (OverflowError for the port, or gaierror for an
        address of the other family). The blocker took it for a name and refused it as a lookup.

        PASSES ON BASE: wildcard and broadcast, which the base already set without a lookup.
        """
        family, host, error = NUMERIC_HOSTS_INET_PTON_DOES_NOT_READ[host_name]
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            with pytest.raises(error) as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, 70000))  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize('host', HOSTS_THE_SOCKET_REFUSES.values(), ids=HOSTS_THE_SOCKET_REFUSES)
    @pytest.mark.parametrize('call_name', CALLS_WITH_DESTINATION)
    def it_raises_the_real_type_error_for_a_host_the_socket_cannot_encode(
        self, test_size: TestSize, host: object, call_name: str
    ) -> None:
        """Verify a host the real socket's idna converter refuses gets its TypeError at every size, not a violation."""
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(TypeError, match=r'encoding of hostname failed|must not contain null') as exc_info:
                CALLS_WITH_DESTINATION[call_name](sock, (host, 9))  # type: ignore[no-untyped-call]
        finally:
            sock.close()
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    @pytest.mark.parametrize(
        ('call', 'error'),
        [
            pytest.param(lambda: socket.getaddrinfo('example.com', '\ud800'), UnicodeError, id='getaddrinfo_port'),
            pytest.param(lambda: socket.getaddrinfo('\ud800', 80), UnicodeError, id='getaddrinfo_host'),
            pytest.param(lambda: socket.getaddrinfo('a' * 64 + '.com', 80), UnicodeError, id='getaddrinfo_long_label'),
            pytest.param(lambda: socket.gethostbyname('\ud800'), UnicodeError, id='gethostbyname'),
            pytest.param(lambda: socket.gethostbyname('example.com\x00'), TypeError, id='gethostbyname_nul'),
            pytest.param(lambda: socket.gethostbyname_ex('\ud800'), UnicodeError, id='gethostbyname_ex'),
            pytest.param(
                lambda: socket.gethostbyaddr(b'example.com\x00'),  # type: ignore[arg-type]
                TypeError,
                id='gethostbyaddr_nul',
            ),
            pytest.param(
                lambda: socket.gethostbyaddr(bytearray(b'\x00')),  # type: ignore[arg-type]
                TypeError,
                id='gethostbyaddr_bytearray',
            ),
            pytest.param(lambda: socket.getfqdn(' \ud800 '), UnicodeError, id='getfqdn'),
            pytest.param(lambda: socket.getfqdn('example.com\x00'), TypeError, id='getfqdn_nul'),
            pytest.param(lambda: socket.getnameinfo(('\ud800', 80), 0), UnicodeError, id='getnameinfo'),
            pytest.param(lambda: socket.getnameinfo(('8.8.8.8\x00', 53), 0), ValueError, id='getnameinfo_nul'),
        ],
    )
    def it_raises_the_real_resolvers_error_for_a_string_it_cannot_encode(
        self, test_size: TestSize, call: Callable[[], object], error: type[Exception]
    ) -> None:
        """Verify a host or port the real resolver cannot encode gets its error at every size, not a violation.

        getaddrinfo() encodes its host with the idna codec and a str port as UTF-8, getnameinfo() its host as
        UTF-8, and the others refuse what the socket's idna converter refuses, all before any lookup.
        """
        blocker = SocketPatchingNetworkBlocker()
        blocker.activate(test_size, EnforcementMode.STRICT)
        try:
            with pytest.raises(error) as exc_info:
                call()
        finally:
            blocker.deactivate()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)

    def it_refuses_a_lookup_whose_port_is_text_it_can_encode(self, mocker: MockerFixture) -> None:
        """Verify a str port getaddrinfo() can encode, NUL and all, leaves the lookup checked by its host.

        PASSES ON BASE: the base checked every such lookup.
        """
        real_getaddrinfo = mocker.MagicMock(return_value=[])

        with (
            _blocker_over_stub('getaddrinfo', real_getaddrinfo, TestSize.SMALL),
            pytest.raises(NetworkAccessViolationError) as exc_info,
        ):
            socket.getaddrinfo('example.com', 'http\x00')

        assert exc_info.value.host == 'example.com'
        real_getaddrinfo.assert_not_called()

    def it_refuses_a_host_whose_class_claims_str_on_a_socket_with_no_family(self) -> None:
        """Verify a medium test's connect() with no socket family, to a host whose __class__ claims str, is refused.

        is_localhost() believed isinstance() and raised its own TypeError for it.
        """
        real_socket_class = socket.socket
        socket.socket = _FamilylessRecordingSocket  # type: ignore[misc,assignment]
        try:
            blocker = SocketPatchingNetworkBlocker()
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                with pytest.raises(NetworkAccessViolationError):
                    sock.connect((_ClaimsToBeStr(), 9))
            finally:
                blocker.deactivate()
        finally:
            socket.socket = real_socket_class  # type: ignore[misc]

        assert sock.sent == []  # type: ignore[attr-defined]

    def it_records_another_datagram_to_a_held_address(self) -> None:
        """Verify a different datagram, sent to the very address object a full buffer held, is recorded.

        The hold was keyed by socket and address alone: the second datagram was taken for the first sent again.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)

        with _warn_blocker_over(_FullOnceRecordingSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'first', address)
            sock.sendto(b'second', address)

        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 2

    def it_records_a_held_buffer_refilled_in_place(self) -> None:
        """Verify the held data object, refilled with other bytes before it is sent again, is recorded as new."""
        violations: list[str] = []
        address = ('127.0.0.1', 53)
        data = bytearray(b'first')

        with _warn_blocker_over(_FullOnceRecordingSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(data, address)
            data[:] = b'second'
            sock.sendto(data, address)

        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 2

    def it_records_a_datagram_sent_again_after_a_full_buffer_once_by_sendmsg(self) -> None:
        """Verify the hold covers sendmsg(): its buffers, sent again to the very address, are not recorded twice.

        PASSES ON BASE: the base held by socket and address.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)
        buffers = [b'x']

        class _SendmsgFullOnceSocket(_RecordingSocket):
            full = True

            def sendmsg(self, buffers: list[bytes], *args: object) -> int:
                if self.full:
                    self.full = False
                    raise BlockingIOError
                return super().sendmsg(buffers, *args)

        with _warn_blocker_over(_SendmsgFullOnceSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendmsg(buffers, [], 0, address)
            sock.sendmsg(buffers, [], 0, address)

        assert violations == ['Attempted network connection to 127.0.0.1:53']

    def it_holds_each_datagram_a_full_transport_buffers_once(self) -> None:
        """Verify a datagram already buffered is not held again when the transport buffers another one.

        Two datagrams buffered, then sent by the event loop: a third send of the first datagram, made after
        that, is a send of its own and is recorded. Holding every buffered datagram again on each send left
        one held after the event loop sent it, and the third send was not recorded.

        PASSES ON BASE: it fails with the transport wrapper holding `[:]` of the buffer, not `[buffered:]`.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)
        first, second = b'first', b'second'
        transport_class = DATAGRAM_TRANSPORT_CLASSES['selector']

        with _blocker_over_datagram_transport(
            transport_class, TestSize.SMALL, EnforcementMode.WARN, sendto=_buffer_like_a_full_selector_transport
        ) as blocker:
            blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            transport = _BufferingTransport(sock)
            transport_class.sendto(transport, first, address)
            transport_class.sendto(transport, second, address)
            _send_buffered_like_the_event_loop(transport)
            sock.sendto(first, address)

        assert violations == ['Attempted network connection to 127.0.0.1:53'] * 3
        assert [args for _, args in sock.sent] == [(first, address), (second, address), (first, address)]  # type: ignore[attr-defined]

    def it_checks_a_held_address_again_once_its_host_was_changed_on_a_socket_with_no_family(self) -> None:
        """Verify a held bytearray host, changed in place, is checked again on a stand-in with no family.

        With no family the address is handed on as given, so the hold must keep the bytes the host held: kept
        as the bytearray itself, it changed with the host, and the send to 203.0.113.9 went unchecked.

        PASSES ON BASE: it fails with _frozen_address() returning a bytearray as it is.
        """
        violations: list[str] = []
        host = bytearray(b'127.0.0.1')
        address = (host, 53)

        with _warn_blocker_over(_FamilylessFullOnceSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            host[:] = b'203.0.113.9'
            sock.sendto(b'x', address)

        assert violations == [
            'Attempted network connection to 127.0.0.1:53',
            'Attempted network connection to 203.0.113.9:53',
        ]

    def it_checks_a_held_address_it_cannot_freeze_again_on_a_socket_with_no_family(self) -> None:
        """Verify a held address with a host the hold cannot freeze (a bytearray subclass) is checked again.

        PASSES ON BASE: it fails with take_held() taking two addresses it could not freeze for the same one.
        """
        violations: list[str] = []
        host = _BytearrayHost(b'127.0.0.1')
        address = (host, 53)

        with _warn_blocker_over(_FamilylessFullOnceSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', address)
            host[:] = b'203.0.113.9'
            sock.sendto(b'x', address)

        assert violations == [
            'Attempted network connection to 127.0.0.1:53',
            'Attempted network connection to 203.0.113.9:53',
        ]

    def it_holds_a_bounded_number_of_datagrams(self) -> None:
        """Verify 1,000 refused datagrams, each to a new address, leave at most 256 held, and the latest still held.

        Each was kept until the blocker deactivated, and every later send scanned them all.
        """
        violations: list[str] = []

        with _warn_blocker_over(_AlwaysFullRecordingSocket, violations) as blocker:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            addresses = [('127.0.0.1', port) for port in range(1000, 2000)]
            for address in addresses:
                with pytest.raises(BlockingIOError):
                    sock.sendto(b'x', address)
            activation = object.__getattribute__(blocker, '_activation')
            held = sum(len(datagrams) for datagrams in activation.pending.values())
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', addresses[-1])

        assert held == 256
        assert len(violations) == 1000


class _BufferThatRaises:
    """Data whose __buffer__() raises an error no buffer is expected to raise (Python 3.12 and later ask it)."""

    def __buffer__(self, flags: int) -> memoryview:
        raise RuntimeError


class _LockThatCountsHeld:
    """Stands in for the lock over the held datagrams: notes how many an activation holds each time it is let go."""

    def __init__(self) -> None:
        self.activation: network_adapter._Activation | None = None
        self.held: list[int] = []

    def __enter__(self) -> None:
        """Take nothing: the test has one thread."""

    def __exit__(self, *_error: object) -> None:
        assert self.activation is not None
        self.held.append(sum(len(datagrams) for datagrams in self.activation.pending.values()))

    def held_since_last_asked(self) -> list[int]:
        """Return the counts noted since the last call."""
        held, self.held = self.held, []
        return held


@pytest.mark.small
class DescribeSocketPatchingNetworkBlockerLeftByTheFixFor58:
    """What the fix for #58 left (#60): an error of the data's own, and lock paths and an order no test held."""

    def it_raises_the_sends_own_error_when_reading_the_data_raises_another(self) -> None:
        """Verify a refused datagram whose __buffer__() raises gets BlockingIOError, and is recorded once.

        On Python 3.11 nothing asks __buffer__(), so there it passes without the fix too.
        """
        violations: list[str] = []
        address = ('127.0.0.1', 53)
        data = _BufferThatRaises()

        with _warn_blocker_over(_AlwaysFullRecordingSocket, violations):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for _attempt in range(2):
                with pytest.raises(BlockingIOError):
                    sock.sendto(data, address)  # type: ignore[call-overload]

        assert violations == ['Attempted network connection to 127.0.0.1:53']

    def it_changes_the_held_datagrams_under_the_lock_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify holding one, letting the oldest go, sending one again and deactivating each finish inside the lock.

        PASSES ON BASE: the base locked all four; no test held any but the first. It fails with take_held() or
        release_held() run without the lock, or with the oldest let go after hold() released it.
        """
        lock = _LockThatCountsHeld()
        monkeypatch.setattr(network_adapter, '_HELD', lock)
        addresses = [('127.0.0.1', port) for port in range(1000, 1257)]

        with _warn_blocker_over(_AlwaysFullRecordingSocket, []) as blocker:
            lock.activation = object.__getattribute__(blocker, '_activation')
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for address in addresses:
                with pytest.raises(BlockingIOError):
                    sock.sendto(b'x', address)
            past_the_bound = max(lock.held_since_last_asked())
            with pytest.raises(BlockingIOError):
                sock.sendto(b'x', addresses[-1])
            sent_again = lock.held_since_last_asked()
        deactivated = lock.held_since_last_asked()

        assert past_the_bound == 256
        assert sent_again == [255, 256]
        assert deactivated == [0]

    def it_takes_the_oldest_of_the_datagrams_held_under_one_key(self) -> None:
        """Verify one data object held twice, refilled in between, is taken in the order it was held.

        PASSES ON BASE: the base took the oldest; no test held it. It fails with _forget() taking the newest.
        Asked of the activation: a transport copies a bytearray, so no send of one holds it twice.
        """
        activation = network_adapter._Activation()
        sock, address, data = object(), ('127.0.0.1', 53), bytearray(b'first')
        activation.hold(sock, address, data, address)
        data[:] = b'second'
        activation.hold(sock, address, data, address)

        data[:] = b'first'

        assert activation.take_held(sock, address, data, address)


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerHeldDatagramsAcrossThreads:
    """The datagrams a full socket buffer kept back are held under a lock (#58).

    Medium: the test starts threads, which the thread monitor reports in small tests.
    """

    def it_holds_datagrams_sent_from_several_threads_at_once(self) -> None:
        """Verify refused datagrams from four threads, past the bound of 256, raise nothing but BlockingIOError.

        No lock guarded the holds: past the bound each hold lets the oldest go, and two threads doing
        that at once raised IndexError or KeyError out of sendto() and left more than 256 held.
        """
        violations: list[str] = []
        escaped: list[Exception] = []
        address = ('127.0.0.1', 5000)

        def send_refused(count: int) -> None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for number in range(count):
                try:
                    sock.sendto(b'datagram %d' % number, address)
                except BlockingIOError:
                    continue
                except Exception as error:  # noqa: BLE001
                    escaped.append(error)

        switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            with _warn_blocker_over(_AlwaysFullRecordingSocket, violations) as blocker:
                send_refused(300)
                threads = [threading.Thread(target=send_refused, args=(500,)) for _ in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                activation = object.__getattribute__(blocker, '_activation')
                held = sum(len(datagrams) for datagrams in activation.pending.values())
                held_count = activation.held_count
        finally:
            sys.setswitchinterval(switch_interval)

        assert escaped == []
        assert (held, held_count) == (256, 256)

    def it_lets_a_held_datagram_go_outside_the_lock(self) -> None:
        """Verify a held datagram whose finalizer waits for another thread's send is not kept waiting.

        The oldest datagram was let go with the lock held, so its finalizer ran there, and the send it
        waited for, on another thread, could not take the lock.

        PASSES ON BASE: the base held no lock; it fails with the lock held while the datagram is let go.
        """
        violations: list[str] = []
        still_sending: list[bool] = []
        address = ('127.0.0.1', 5000)

        def send_refused(data: object) -> None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with suppress(BlockingIOError):
                sock.sendto(data, address)  # type: ignore[call-overload]

        class _SendsFromAnotherThreadWhenLetGo:
            def __del__(self) -> None:
                sender = threading.Thread(target=send_refused, args=(b'sent by the finalizer',))
                sender.start()
                sender.join(timeout=5)
                still_sending.append(sender.is_alive())

        with _warn_blocker_over(_AlwaysFullRecordingSocket, violations):
            send_refused(_SendsFromAnotherThreadWhenLetGo())
            for number in range(256):
                send_refused(b'datagram %d' % number)

        assert still_sending == [False]

    def it_lets_a_thread_that_has_the_lock_send(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify a send made by the thread that has the lock returns: the collector can run a finalizer there.

        PASSES ON BASE: the base's lock was re-entrant; no test held it. It fails with a plain Lock.
        """
        # A lock of the adapter's kind, for this thread only: were it a plain Lock, the thread would keep it.
        lock = type(network_adapter._HELD)()

        def send_with_the_lock() -> None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with lock, suppress(BlockingIOError):
                sock.sendto(b'sent by a finalizer', ('127.0.0.1', 5000))

        with _warn_blocker_over(_AlwaysFullRecordingSocket, []):
            with monkeypatch.context() as patched:
                patched.setattr(network_adapter, '_HELD', lock)
                sender = threading.Thread(target=send_with_the_lock, daemon=True)
                sender.start()
                sender.join(timeout=5)
            still_sending = sender.is_alive()

        assert not still_sending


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
