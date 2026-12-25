# Network Isolation for Hermetic Tests

Network isolation is a test enforcement mechanism that prevents tests from making network connections during execution. This ensures tests are **hermetic** - running entirely in memory with no external dependencies.

When enabled, the pytest-test-categories plugin intercepts socket connections and either blocks them or warns about them, depending on your configuration.

## Why Network Isolation Matters

Tests that access the network introduce several problems:

### Flaky Tests

Network-dependent tests fail intermittently due to:

- DNS resolution failures
- Service outages or maintenance windows
- Network timeouts under load
- Rate limiting from external APIs
- Certificate expiration or rotation

### Slow Tests

Network I/O adds latency that compounds across your test suite:

- DNS lookups: 10-100ms per request
- TCP connection establishment: 20-200ms
- TLS handshake: 50-500ms
- HTTP round trips: 100ms-2s+

A test suite with 1,000 tests, each making one network call averaging 200ms, adds over 3 minutes to your CI pipeline.

### Non-Deterministic Tests

External services return different data over time:

- API responses change as data is modified
- Third-party services update their schemas
- Time-dependent data (timestamps, counters) varies between runs
- Geographic routing returns different results

### Parallelization Issues

Network-dependent tests create resource contention:

- Connection pool exhaustion
- Rate limit collisions
- Port conflicts for mock servers
- Shared state on external services

## Test Size Restrictions

Network isolation follows Google's test size definitions from "Software Engineering at Google":

| Test Size | Network Access | Rationale |
|-----------|---------------|-----------|
| Small     | **Blocked**   | Must be hermetic, run in memory only |
| Medium    | Localhost only | May use local services (databases, caches) |
| Large     | Allowed       | Integration tests may access real services |
| XLarge    | Allowed       | End-to-end tests may access real services |

### Small Tests

Small tests are the foundation of a healthy test suite. They must be:

- **Fast**: Complete in under 1 second
- **Hermetic**: No external dependencies
- **Deterministic**: Same input always produces same output
- **Parallelizable**: Safe to run concurrently with other tests

Network isolation enforces hermeticity by blocking all network access in small tests.

### Medium Tests

Medium tests may access localhost services, enabling:

- Database integration tests with local containers
- Cache integration tests with local Redis/Memcached
- Service integration tests with local mock servers

External network access is blocked to maintain reproducibility.

### Large and XLarge Tests

Large and XLarge tests may access external networks for:

- End-to-end testing against staging environments
- Contract testing against real service dependencies
- Performance testing against production-like infrastructure

## How It Works

The plugin intercepts network connections by patching Python's socket module:

### Patched Entry Points

The following network entry points are intercepted:

- `socket.socket.connect` - TCP connection establishment
- `socket.socket.connect_ex` - Non-blocking connection
- `socket.create_connection` - High-level connection helper
- `socket.socket.sendto` / `sendmsg` with a destination address - a connectionless (for example
  `SOCK_DGRAM`) socket can send to an address without ever calling `connect()`, so that
  destination gets the same check `connect()` applies. asyncio sends through these methods, so
  `loop.sock_sendto()` raises the violation too
- asyncio's datagram transports' `sendto()` (the transport `loop.create_datagram_endpoint()`
  returns, selector and proactor loops) - the transport catches whatever its socket's `sendto()`
  raises, logs a fatal write error and closes itself, so the destination is checked in the
  transport's `sendto()` before that, and the violation is raised in the code that sent. A
  transport made with `remote_addr` sends to the address `connect()` already checked; with
  `allow_broadcast=True` asyncio does not connect the socket, so that address is checked at each `sendto()`.
  `sendto(data, other)` on such an endpoint gets asyncio's own `ValueError: Invalid address` (it sends
  nothing), and a send in WARN mode is recorded once, not once by the transport and again by its socket.
  That holds for a datagram the socket could not take at once (its buffer was full), which the transport
  keeps and the event loop sends later, and for the send `loop.sock_sendto()` (or any caller) makes again
  after `BlockingIOError`: the very same data object, holding the same bytes, through the same socket to
  the very same address object. Another datagram to that address object is a send of its own, and is recorded
- `socket.getaddrinfo`, `gethostbyname`, `gethostbyname_ex`, `getnameinfo`, `gethostbyaddr`, `getfqdn` -
  name resolution. Small tests may call none of them; medium tests may resolve `localhost` or a
  loopback address only. `getfqdn()` with no name (or `''`, `'0.0.0.0'`, `'::'`) names the local
  host, so a medium test may call it (a bytes name is the local host only when empty: `b'0.0.0.0'`
  is looked up); note that `smtplib.SMTP`, `http.server.HTTPServer`, `wsgiref.simple_server` and
  `email.utils.make_msgid()` call `getfqdn()` themselves. A refused lookup is reported as one,
  with no port: `Attempted name lookup of 127.0.0.1 (socket.getfqdn())`, which is what a small
  test building `HTTPServer(('127.0.0.1', 0), handler)` gets. An argument the real resolver
  refuses before it looks anything up (`getfqdn(None)`, `gethostbyname(123)`, a bytearray
  host for `getaddrinfo()`), or arguments that do not fit its parameters (`getaddrinfo('example.com')`
  with no port, `getnameinfo(sockaddr)` with no flags, `gethostbyname('example.com', 'x')`), gets the
  resolver's own `TypeError` or `AttributeError` at every size. So does a string it cannot encode: a
  `getaddrinfo()` host the idna codec refuses (`'\ud800'`, a label over 63 characters) or a port that is
  no UTF-8 (`getaddrinfo(host, '\ud800')`; `UnicodeError`), a `getnameinfo()` host that is no UTF-8 or holds
  a NUL, and a `gethostbyname()`, `gethostbyname_ex()`, `gethostbyaddr()` or `getfqdn()` host that is a
  non-ASCII `str` the idna codec refuses or holds a NUL (`UnicodeError`, `TypeError`). So does a number it cannot parse:
  a `getaddrinfo()` family, type, proto or flags that is not an integer (`TypeError`) or does not fit a
  C int (`flags=2**40`; `OverflowError`), a `getaddrinfo()` port that is not an `int`, `str`, `bytes`
  or `None` (`OSError: Int or String expected`; a `bool` port is checked by its host instead, because
  CPython 3.14 accepts one and looks the host up), and a `getnameinfo()` flags, sockaddr port, flowinfo or
  scope_id of the wrong type, a flags or port outside a C int, or a flowinfo above 20 bits. A number with
  `__index__` is read once and handed on as the `int` it gave
- `ssl.SSLSocket._real_connect` (which `connect()` and `connect_ex()` call) and `sendto` - a socket wrapped with
  `SSLContext.wrap_socket()` and then connected. `SSLSocket` subclasses the socket class bound when
  `ssl` was imported, not the patched one, so these are patched on `SSLSocket` itself. `sendto()` is
  included because with `MSG_FASTOPEN` (TCP Fast Open, Linux) it connects an unconnected socket;
  `SSLSocket.sendmsg()` always raises `NotImplementedError`

### Address Families

Every destination a socket names (the address passed to `connect()` and `connect_ex()`, and the
destination passed to `sendto()` and `sendmsg()`) is checked for every address family, not only
`(host, port)` tuples:

| Address | Small | Medium | Large/XLarge |
|---------|-------|--------|--------------|
| `AF_INET` / `AF_INET6` `(host, port)` (host `str`, `bytes` or `bytearray`) | Blocked | Localhost only | Allowed |
| `AF_UNIX` path (`str`/`bytes`) or abstract-namespace name | Blocked | Allowed (local IPC) | Allowed |
| Any other family (`AF_PACKET`, `AF_NETLINK`, `AF_BLUETOOTH`, `AF_VSOCK`, ...) | Blocked | Blocked | Allowed |

A unix-domain socket never leaves the machine, so a medium test may use one (a local database or
Docker daemon socket, for example). A small test may not: `socket.connect('/var/run/docker.sock')`
is reported as a violation against `unix:/var/run/docker.sock`, and
`socket.socket(AF_UNIX, SOCK_DGRAM).sendto(b'x', '/dev/log')` against `unix:/dev/log`. A non-IP
address has no port, so none is shown, and the suggested fixes name the size that may use it.

A bytes host is checked as the text it spells, as the real socket resolves it: a medium test may
connect to `(b'127.0.0.1', port)`, and `(b'93.184.216.34', 443)` is reported as `93.184.216.34:443`.

A host of a `str` or `bytes` subclass is checked as the value it holds, never as what its own
`__str__`, `lower()` or `__bytes__` say, and the real call is handed that value as a plain `str`:
the real socket and resolvers look a `str` subclass up as what its own `encode()` returns, so a
host checked as `127.0.0.1` could otherwise be looked up as anything. This applies to the socket
methods, `SSLSocket`, the datagram transports and every resolver. A port with `__index__` (a
numpy integer, say) is read once, and handed on as the `int` it gave.

A call the real socket rejects with `TypeError` before it reaches the network is passed to it
unchecked, so the caller gets that `TypeError` at every size, not a violation: an IP address that is
not a tuple, has the wrong length, or has a host that is not `str`/`bytes`/`bytearray` or a port
(or IPv6 flowinfo or scope_id) that is not an integer (`sendto(data, 0)`, `connect(('127.0.0.1',))`,
`connect(('::1', 9, 'x'))`), an `AF_UNIX` address that is neither a `str` nor bytes-like (`connect(123)`,
`connect(None)`), a host the socket's idna converter refuses (a non-ASCII `str` the idna codec cannot
encode, or a host with a NUL in it: `connect(('127.0.0.1\0', 9))`), an address passed by keyword to a
plain socket, and missing or extra arguments. Types are read as the real socket reads them: an object
whose `__class__` claims to be a `str`, `bytes`, `bytearray` or `tuple` is none of them, and gets the
real `TypeError`; a port, flowinfo or scope_id has `__index__` when its type's namespaces define it,
as the real socket reads it, even when its metaclass hides the name from `hasattr()`. A port too large
for a C int (`2**40`) gets the real `OverflowError` the same way. A port outside 0-65535
(`connect(('127.0.0.1', 70000))`) and an IPv6 flowinfo above 20 bits (`connect(('::1', 9, 2**20))`) get
it too when the host is a numeric address the C library reads without a lookup: what `inet_pton`
reads, and what the real socket then hands to `getaddrinfo()`, which parses `127.1`, `0x7f.0.0.1`,
`2130706433`, full-width digits (which the idna codec makes ASCII) and a scoped `fe80::1%lo` itself, and
refuses an address of the other family (`127.0.0.1` on an `AF_INET6` socket; `gaierror`), all without a
lookup. The blocker asks the C `getaddrinfo()` with `AI_NUMERICHOST`, which never looks anything up.
But the real socket resolves any other host before it checks those ranges:
`connect(('example.com', 70000))` looks `example.com` up first, so it is checked as that host and
refused where the size forbids it. An `AF_UNIX` path given as any bytes-like object (a
`memoryview`, say) is reported as the path it holds.

### Wrapper Lifetime

Each wrapper checks only while the activation that installed it lasts. A wrapper a caller kept
(`from socket import getaddrinfo` during a test), or a socket made during the test, delegates
unchecked once the blocker is deactivated; it does not keep enforcing the size of a test that has
ended. Nested blockers may be deactivated in any order: a blocker deactivated while another one
patched over it leaves that patch, and its check, in place, and the attributes end up as they were
before the first one activated.

### Not Intercepted

- `send()`, `sendall()`, `sendfile()`, and `sendmsg()` without a destination address: these can
  only reach the peer an earlier `connect()` named, and that `connect()` was checked.
- Sockets created before the blocker activates, and sockets made through a `socket` class bound
  earlier (`from socket import socket` at import time): these are not instances of the patched
  socket class. `socket.socketpair()` and `socket.fromfd()` are covered, because the standard
  library builds them from the module's `socket` name. `ssl.SSLSocket` is such a class and is
  covered (see above), but a subclass of it that overrides `_real_connect()` or `sendto()` (or
  `connect()` or `connect_ex()` without calling `super()` or `_real_connect()`) is not.
- Datagram transports of event loops other than asyncio's own (uvloop, for example): only
  asyncio's selector and proactor transports are patched. Another loop's transport still sends
  through a checked socket, so nothing is sent, but it may swallow the violation as asyncio's did.
  uvloop is not run by any test.

### Known Limits

- Tested platforms: the blocker patches private standard-library names
  (`asyncio.selector_events._SelectorDatagramTransport`, `asyncio.proactor_events._ProactorDatagramTransport`,
  `ssl.SSLSocket._real_connect`). CI runs the network blocker's tests on CPython 3.11, 3.12, 3.13 and
  3.14 on Linux. The proactor transport is tested over a stand-in for its `sendto()` only: no test runs a
  real proactor event loop, which is Windows-only.
- Not run by any test, so not known to work: the rest of the suite on CPython 3.11, 3.12 and 3.14 (only
  CI's per-version job runs there, and only the external-systems tests and the network blocker's); a real proactor loop (it
  needs Windows, and no Windows runner is configured); uvloop (not a dependency, and its transports are
  not patched: see above); a real TLS handshake (the `SSLSocket` tests wrap a socket without one, since
  the check runs in `_real_connect()` before any handshake starts, and a handshake needs certificates
  and a TLS server); a real full socket buffer (every test that holds a datagram back simulates the
  kernel's `EAGAIN` with a socket subclass whose `sendto()` raises `BlockingIOError`). The real-error checks follow the CPython 3.13 socket module's parsing; the errors
  they leave to the real call are the ones its `getsockaddrarg()`, `getaddrinfo()` and `getnameinfo()`
  raise, which have the same order on 3.11 to 3.14 as far as their source shows, but were run on 3.13 only.
- The remote address an asyncio datagram endpoint was made with is handed to the socket as given. When
  that socket was made before the blocker activated, a host of a
  `str` subclass in it is checked as what it holds but looked up as what its `encode()` returns.
- Real-error parity covers the errors above only. An address of another family (`AF_PACKET`,
  `AF_NETLINK`, ...) that the real socket would reject, an `AF_UNIX` path too long for the platform
  (`OSError`), an ASCII host that `gethostbyname()`, `gethostbyname_ex()`, `gethostbyaddr()` or
  `getfqdn()` may refuse as they encode it with the idna codec (a label over 63 characters; not run, so
  left checked), a `getnameinfo()` sockaddr
  whose host is a name (it resolves only numeric hosts: `gaierror`) or whose length does not fit the
  address family (`OSError`), and an `int` `getaddrinfo()` port the platform's C `long` cannot hold
  (CPython 3.13 hands it to the C library, which may refuse it with `gaierror`; older versions may raise
  `OverflowError`; it is left checked so that no version hands such a lookup on unchecked) are still
  reported as violations where the size forbids the destination.
- A datagram held back by a full buffer is recognised by its socket, its very address object and its
  very data object. One that is never sent stays held until the blocker is deactivated: one whose
  `sendto()` raised `BlockingIOError` and whose caller gave up on it, or one still in the buffer of a
  transport that was closed. A later send of that same data object through that socket to that
  same address object is then not checked, nor recorded in WARN mode, while the address names the host and
  port that were checked and the data holds the same bytes: nothing tells it from the datagram sent again.
  If that send is refused too, it is held in turn, and hides the next one, until one is accepted.
  Once the address names another (a bytearray host changed in
  place), or cannot be compared, it is checked as a new send. Data with no buffer (`sendmsg()`'s list of
  buffers), or whose own `__buffer__()` raises, is recognised by its identity alone. At most 256 datagrams are held at once: past that the
  oldest is let go, and if it is ever sent it is checked, and in WARN mode recorded, a second time.
- The data of a send is not checked before its destination is. Data the real `sendto()` refuses (a released
  `memoryview`: `ValueError`; an `int`: `TypeError`) to a destination the size forbids is a violation in
  STRICT mode, and in WARN mode is recorded before that error follows. So a held datagram whose
  `memoryview` was released is recorded a second time when it is sent again. Left so because
  the call is a mistake either way, and in WARN mode its real error still reaches the caller.
- Held datagrams are kept under a lock, which keeps threads apart but not two sends of one thread: a signal
  handler, or a finalizer the garbage collector runs, that sends a datagram a full buffer refuses while its
  thread is noting another can raise `KeyError` or `IndexError` out of `sendto()` and leave more than 256
  held. Left so because it takes such a handler, a full buffer and that very moment, and a lock that kept the
  handler out would hang the thread instead.
- Activating and deactivating blockers from several threads at once is not supported: it can raise
  `RecursionError` and leave the socket module patched. The names patched are the whole process's, and the plugin
  activates one blocker at a time, on the thread that runs the test.
- A numeric address of the other family, which glibc refuses without a lookup (musl too, by its source;
  not run), is passed to the real socket unchecked when its port or flowinfo is out of range. Another C
  library could look it up first (not run: CI runs on Linux with glibc).

### Connection Interception

When a test attempts to connect:

1. The blocker intercepts the `connect()` call, or the `sendto()`/`sendmsg()` call that names a destination
2. It extracts the target host and port (or, for a non-IP address, the socket path or address)
3. It checks if the connection is allowed based on test size and address family
4. For violations, it either raises an exception (STRICT) or warns (WARN)

A name lookup is checked the same way by host, and reported as a lookup: `Attempted name lookup of
example.com (socket.getaddrinfo())`, with suggested fixes for the lookup rather than for an HTTP call.

## Enabling Network Isolation

Network isolation is controlled by the `test_categories_enforcement` configuration option.

### Configuration via pyproject.toml

```toml
[tool.pytest.ini_options]
# Enable network isolation enforcement
test_categories_enforcement = "strict"
```

### Configuration via pytest.ini

```ini
[pytest]
test_categories_enforcement = strict
```

### Configuration via Command Line

```bash
pytest --test-categories-enforcement=strict
```

## Enforcement Modes

The plugin supports three enforcement modes:

### STRICT Mode

```toml
test_categories_enforcement = "strict"
```

In strict mode, network violations immediately fail the test with a detailed error message:

```
[TC001] Network Access Violation
Test: tests/test_api.py::test_fetch_user
Category: SMALL

What happened:
  Attempted network connection to api.example.com:443

How to fix:
  1. Mock the network call using responses, httpretty, or respx
  2. Use dependency injection to provide a fake HTTP client
  3. Change test category to @pytest.mark.medium (if network is required)

Documentation: https://pytest-test-categories.readthedocs.io/errors/TC001
```

Use strict mode in CI pipelines to catch violations before merge.

### WARN Mode

```toml
test_categories_enforcement = "warn"
```

In warn mode, network violations emit a warning but allow the test to continue:

```
PytestWarning: Network access violation in test_fetch_user:
attempted connection to api.example.com:443
```

Use warn mode during migration to identify violations without breaking the build.

### OFF Mode

```toml
test_categories_enforcement = "off"
```

In off mode, network isolation is disabled entirely. Use this for:

- Legacy test suites not yet ready for enforcement
- Specific test runs that require network access
- Debugging network-related test issues

## Common Remediation Strategies

### 1. Use responses Library

For tests using the `requests` library:

```python
import responses
import requests
import pytest

@pytest.mark.small
@responses.activate
def test_fetch_user():
    responses.add(
        responses.GET,
        "https://api.example.com/users/123",
        json={"id": "123", "name": "Alice"},
        status=200,
    )

    response = requests.get("https://api.example.com/users/123")

    assert response.json()["name"] == "Alice"
```

### 2. Use respx Library

For tests using the `httpx` library:

```python
import httpx
import respx
import pytest

@pytest.mark.small
@respx.mock
def test_fetch_user():
    respx.get("https://api.example.com/users/123").respond(
        json={"id": "123", "name": "Alice"}
    )

    response = httpx.get("https://api.example.com/users/123")

    assert response.json()["name"] == "Alice"
```

### 3. Use Dependency Injection

Design code to accept HTTP clients as parameters:

```python
from unittest.mock import Mock
import httpx
import pytest

# Production code
def fetch_user(user_id: str, client: httpx.Client | None = None) -> dict:
    client = client or httpx.Client()
    response = client.get(f"https://api.example.com/users/{user_id}")
    return response.json()

# Test code
@pytest.mark.small
def test_fetch_user():
    mock_client = Mock(spec=httpx.Client)
    mock_response = Mock()
    mock_response.json.return_value = {"id": "123", "name": "Alice"}
    mock_client.get.return_value = mock_response

    result = fetch_user("123", client=mock_client)

    assert result["name"] == "Alice"
```

### 4. Use pytest-mock

For simple mocking scenarios:

```python
import pytest

@pytest.mark.small
def test_fetch_user(mocker):
    mock_get = mocker.patch("requests.get")
    mock_get.return_value.json.return_value = {"id": "123", "name": "Alice"}

    from myapp.users import fetch_user
    result = fetch_user("123")

    assert result["name"] == "Alice"
```

### 5. Use VCR.py for Record/Replay

For complex API interactions:

```python
import vcr
import pytest

@pytest.mark.small
@vcr.use_cassette("tests/cassettes/user_123.yaml")
def test_fetch_user():
    # First run records the interaction
    # Subsequent runs replay from cassette
    from myapp.users import fetch_user
    result = fetch_user("123")

    assert result["name"] == "Alice"
```

### 6. Recategorize the Test

If the test legitimately requires network access, it's not a small test - recategorize it:

```python
import pytest

@pytest.mark.medium  # Medium tests can access localhost
def test_database_integration(local_postgres):
    from myapp.repos import UserRepository
    repo = UserRepository(local_postgres)
    user = repo.create(name="Alice")
    assert user.id is not None

@pytest.mark.large  # Large tests can access external networks
def test_staging_api():
    import httpx
    response = httpx.get("https://staging.example.com/health")
    assert response.status_code == 200
```

The test size defines the constraints, not the other way around.

## Best Practices

### 1. Start with WARN Mode

When first enabling network isolation, use warn mode to identify all violations:

```bash
pytest --test-categories-enforcement=warn 2>&1 | grep "Network access violation"
```

### 2. Fix Violations Systematically

Address violations in order of test frequency:

1. Fix small tests first (they run most often)
2. Then medium tests
3. Large tests typically need network access

### 3. Use Mocking Libraries

Replace network calls with mocks using established libraries:

- **requests**: Use `responses` or `requests-mock`
- **httpx**: Use `respx`
- **aiohttp**: Use `aioresponses`
- **urllib**: Use `responses` or manual patching

### 4. Consider Test Size Carefully

If a test genuinely requires network access, consider whether it belongs in a different size category:

- **Small**: Unit tests, pure functions, isolated components
- **Medium**: Integration with local services
- **Large**: Integration with external services

### 5. Use Localhost Services for Medium Tests

For database and service integration:

```python
import pytest

@pytest.fixture(scope="session")
def postgres_container():
    """Start a PostgreSQL container for medium tests."""
    import docker
    client = docker.from_env()
    container = client.containers.run(
        "postgres:15",
        detach=True,
        ports={"5432/tcp": None},
        environment={"POSTGRES_PASSWORD": "test"},
    )
    yield container
    container.stop()
    container.remove()

@pytest.mark.medium
def test_user_repository(postgres_container):
    # Test with real database on localhost
    ...
```

## Troubleshooting

### "NetworkAccessViolationError" in tests that don't make network calls

Some libraries make network calls during import or initialization:
- Analytics/telemetry libraries
- Configuration loaders that fetch from URLs
- Logging handlers that send to remote services

**Solution**: Mock the library at import time or disable the network-calling feature.

### "Connection to localhost blocked in medium test"

Ensure you're using the correct test marker:

```python
@pytest.mark.medium  # Not @pytest.mark.small
def test_with_local_database():
    ...
```

### "Test passes locally but fails in CI"

Common causes:
1. Different network configurations in CI
2. Firewall rules blocking connections
3. DNS resolution differences

**Solution**: Use mocking instead of relying on network access.

## Related Documentation

- [Architecture Decision Record: Network Isolation](../architecture/adr-001-network-isolation.md)
- [Test Sizes](test-sizes.md)
- [Filesystem Isolation](filesystem-isolation.md)
- [Configuration Reference](../configuration.md)
