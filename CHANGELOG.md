# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- JSON report (`--test-size-report=json`): the `distribution` object gains a `large_xlarge` entry with the combined count, percentage and target, and the `large` and `xlarge` entries now carry `"target": null` (they had invented 80%/20% shares of the combined target). A consumer that sums every `distribution` entry must skip `large_xlarge`, or it counts large and xlarge tests twice
- A distribution target or tolerance the plugin cannot use (out of range, a zero tolerance, non-numeric ini text) now stops the run with a usage error naming the options. These values were silently ignored before, together with every valid one

### Fixed

- Fix what the network blocker fix for #58 left (#60). A datagram a full buffer refused, whose data object's `__buffer__()` raises an error other than `TypeError`, `ValueError` or `BufferError`, now gets the `BlockingIOError` of its send, not that error. The network isolation guide names what stays: a refused datagram its caller gives up on hides later sends of the same objects until one is accepted, data the real `sendto()` refuses is still a violation, a signal handler that sends while its thread is noting another datagram, and activating blockers from several threads. The reporting guide says how an `xfail` test, a skip in a teardown and a rerun's setup error are shown
- Fix what the network blocker and report fixes for #57 left (#58). A port (or resolver number) whose class's metaclass hides `__index__` from `hasattr()` is read as the real socket reads it, from the class's namespaces: such a port was handed on unchecked, and a medium test's `sendto()` or `connect()` to `('203.0.113.9', port)` reached the socket. A numeric host the C library parses itself (`127.1`, `0x7f.0.0.1`, full-width digits, a scoped `fe80::1%lo`, an address of the other family) with a port out of range now gets the real `OverflowError` or `gaierror`, not a violation; so does a host the socket's idna converter refuses (a `str` it cannot encode, a NUL: `TypeError`), a `getaddrinfo()` host or port string it cannot encode (`getaddrinfo(host, '\ud800')`: `UnicodeError`), and the same for `getnameinfo()`, `gethostbyname()`, `gethostbyname_ex()`, `gethostbyaddr()` and `getfqdn()`. `is_localhost()` reads a host's type, not its `__class__`, and refuses one that only claims `str` instead of raising its own `TypeError`. WARN mode: a datagram a full buffer held back is held by its data too, so a different datagram (or the same buffer refilled) to the same address object is recorded; at most 256 are held at once. The detailed and JSON reports say `SKIP` / `"skipped"` for a skipped test and `ERROR` / `"error"` for one whose setup or teardown raised, not `Pass` / `"passed"` (a skip in the test itself was `FAIL` in the detailed report)
- Fix what the network blocker and worker duration fixes below left (#57). The network blocker now leaves more calls the real socket or resolver refuses before reaching the network to that call, so the caller gets its error at every size instead of a violation: an IPv6 address whose flowinfo is above 20 bits (`OverflowError`) or whose flowinfo or scope_id is not an integer (`TypeError`); a port too large for a C int; a `getaddrinfo()` family, type, proto or flags that is not an integer or does not fit a C int, and a port that is not an `int`, `str`, `bytes` or `None` (`OSError`); a `getnameinfo()` flags, sockaddr port, flowinfo or scope_id it cannot parse; and a host or address whose `__class__` claims to be a `str`, `bytes`, `bytearray` or `tuple`, which got the blocker's own `TypeError` (`descriptor '__str__' requires a 'str' object`): types are now read from the object's type, as the real socket reads them. Each such number with `__index__` is read once and handed on as the `int` it gave. A port outside 0-65535 with a host name is no longer passed on unchecked: the real socket looks the host up before it checks the port's range, so a small test's `connect(('example.com', 70000))` made a DNS lookup; it is now checked as that host (with a numeric host it still gets the real `OverflowError`). In WARN mode a datagram a full socket buffer held back is recorded once: asyncio's selector datagram transport sends it later from the event loop, and `loop.sock_sendto()` sends it again after `BlockingIOError`, and each was checked and recorded a second time. The detailed report (`--test-size-report=detailed`) lists a test with no recorded duration, such as one whose worker duration the xdist controller dropped, as `n/a` instead of `0.0s`. The test of the bytearray host copy now holds every socket call and resolver, not `sendto()` alone. The network isolation guide names what is still not run by any test (Python 3.11, 3.12 and 3.14 beyond CI's per-version job, a real proactor loop, uvloop, a real TLS handshake) and the real errors still reported as violations
- Fix what the earlier network blocker fixes below left. A host of a `str` or `bytes` subclass is checked as the value it holds: one whose `__str__` said `127.0.0.1` or `localhost` (or whose `lower()` or `__bytes__` did) passed a medium test's localhost check for any host, at `connect()`, `sendto()`, `sendmsg()` and every resolver, and `is_localhost()` is fixed the same way. The real call is now handed that value as a plain `str`, since the real socket and resolvers look a `str` subclass up as what its own `encode()` returns. A port with `__index__` is read once and handed on as the `int` it gave. Calls the real method refuses before it reaches the network now get its error at every size instead of a violation: a port outside 0-65535 (`OverflowError`), an `AF_UNIX` address that is neither a `str` nor bytes-like (`connect(123)`, `connect(None)`; `TypeError`), resolver calls whose arguments do not fit (`getaddrinfo('example.com')`, `getnameinfo(sockaddr)` with no flags, `gethostbyname('example.com', 'x')`; `TypeError`), and an asyncio datagram transport's `sendto(data, other)` on an endpoint made with another remote address (`ValueError: Invalid address`). An `AF_UNIX` path given as a `memoryview` is reported as the path. A WARN-mode send through an asyncio datagram transport is recorded once, not once by the transport and again by its socket. New tests hold guards no test held (each wrapper's check stopping with its activation, wrapping what a dead wrapper wrapped, reading addresses with tuple's own methods, both datagram transports), and CI's per-version job now runs the network blocker's tests on Python 3.11 to 3.14, since the blocker patches private standard-library names. The guide lists what is still not covered (a real proactor loop, uvloop, other families' malformed addresses)
- Fix what the `sendto()`/`sendmsg()`, `SSLSocket` and resolver fixes below left in the network blocker. An asyncio datagram transport's `sendto()` to a forbidden address now raises the violation in the code that sent: the transport caught it from its socket, logged a fatal write error and closed itself, so the test passed (asyncio's selector and proactor transports are patched; uvloop's are not). `ssl.SSLSocket._real_connect()`, which `connect()` and `connect_ex()` call, is patched in their place, so calling it directly no longer bypasses the check. A bytes or bytearray IP host (`(b'127.0.0.1', port)`), which the real socket accepts, is checked as the text it spells, so a medium test may use a bytes loopback host and a refused one is reported as text. A refused name lookup is now reported as a lookup, with no port (`Attempted name lookup of 127.0.0.1 (socket.getfqdn())`) and with remediation for a lookup, naming the standard-library classes that call `getfqdn()` themselves. A small test building `http.server.HTTPServer(('127.0.0.1', 0), ...)` used to be told of a `network connection to 127.0.0.1:0` and pointed at HTTP mocking libraries. `NetworkAccessViolationError` gains a `resolver` attribute, and `pytest_test_categories.exceptions` exports `describe_network_violation`, which words what a violation attempted. A call the real method rejects before it reaches the network gets the real `TypeError` (or `AttributeError`) at every size instead of a violation: a malformed IP address, `sendto(data, 0)`, `sendto(data, 0, None)`, missing or extra arguments, an address passed by keyword, and resolver arguments such as `getfqdn(None)`, `getfqdn(123)` or `gethostbyname(None)`. A wrapper now enforces only while the activation that installed it lasts: a kept `socket.getaddrinfo`, an `SSLSocket` method or a socket made during the test no longer enforce the size of a test that has ended, and nested blockers deactivated out of order neither drop the inner one's checks nor leave the outer one's wrappers installed. A blocker can be deep-copied, pickled and `model_copy(deep=True)`-ed again (the resolver guard's `threading.local` moved off it). `ConnectionAttempt.port` and the port arguments of `NetworkBlockerPort` and `FakeNetworkBlocker` are `int | None`, and the fake's WARN message no longer appends `:None`
- Fix the medium-test external systems warning (`ExternalSystemsWarning`) missing four more ways a test reaches `docker` or `testcontainers`, and its code inspection re-disassembling the same code on every medium test. A helper factory wrapped in `functools.lru_cache` or `functools.cache` (and a `functools.cached_property` getter) is now unwrapped and inspected; a same-module class's methods are inspected together with those inherited from its same-module base classes; `setup_method`, `setup_class`, `setup_module`, `setup_function` and their teardowns, unittest's `setUpClass`/`tearDownClass` (all run through fixtures pytest generates, which the inspection now follows through their closures) and a unittest `TestCase`'s `setUp`/`tearDown` are inspected; and `pytest.importorskip`, `importlib.import_module` and `__import__` called with a literal package name count as imports once the module they name is loaded (so `importorskip` of a module that is not installed, which skips the test, does not warn), including inside an assertion pytest has rewritten. A class held in a closure is not followed (`super()` keeps a method's own class there), and a method that names its own class is followed only into what it reads from it. Each code object is now disassembled once per process, in one pass instead of three, and its facts are cached for as long as the code object lives; names are still looked up on every test, so a rebound global is seen. On CPython 3.13 a test reaching a module-level instance of a 100-method class went from about 16 ms to about 0.6 ms per scan. CI now runs the external-systems tests on Python 3.11, 3.12, 3.13 and 3.14, since the opcodes the inspection reads differ between them. Helpers and base classes from other modules, `functools.partial` and other decorators without `__wrapped__`, and import functions given a computed name are still not followed
- Fix the terminal distribution status block ignoring configured distribution targets. It judged the distribution against fixed thresholds (more than 8% large/xlarge, less than 75% or 50% small, more than 20% medium) and printed fixed ranges such as `target: 2-8%`, whatever `--test-categories-*-target`, `--test-categories-tolerance` or the ini settings said, while validation and the JSON report used the configured targets. The status now takes its ranges and thresholds from the session's distribution config: each warning names the configured range (`target: 23-27%` for a 25% target with a tolerance of 2), and a small share is critical 25 points below the configured small range. With the default targets the messages are unchanged
- Fix the xdist controller trusting a worker's distribution counts. `deserialize_distribution_counts` called `.get()` on the payload and passed the values on unchecked, so a payload that was not a dict raised `AttributeError` in `pytest_testnodedown`, a negative or non-numeric count raised a `ValidationError` there, and a numeric string or float was coerced into a count. A payload that is not a dict now counts as no tests (so the next worker's counts are used), and a count that is not a non-negative integer is zeroed while the valid counts next to it are kept
- Fix the terminal distribution status block saying "Great job! Your test distribution is on track." for a distribution that distribution validation rejects. It checked only large/xlarge above its maximum, small below its minimum and medium above its maximum, so 9 small tests and 1 medium (90% small, over the 75-85% range) or a large/xlarge share under its configured minimum were reported on track while validation warned or, in strict mode, failed the run. The block now also warns when small tests are above their range, medium tests below theirs or large/xlarge tests below theirs (for example `Small tests are 90.00% of the suite (target: 75-85%)`), so it says "on track" exactly when validation accepts the distribution. The existing warnings and their priority are unchanged
- Fix a worker distribution count too large for a float crashing the xdist controller's run after aggregation. `deserialize_distribution_counts` kept any non-negative integer, so a count such as `10**400` was stored and raised `OverflowError: int too large to convert to float` when the terminal summary, distribution validation or the JSON report computed percentages. A count above `MAX_WORKER_TEST_COUNT` (`2**53`, the largest integer a float holds exactly; no real run collects that many tests) is now zeroed like the other bad counts
- Fix a worker duration or execution time no real run can have crashing or misleading the xdist controller's reports. `merge_report_data` and `merge_suggestion_data` kept any int or float a worker sent, so an int too large for a float (`10**400`) raised `OverflowError` in the detailed report (`--test-size-report=detailed`) and in suggestion mode (`--test-categories-suggest`), and a `ValidationError` in the JSON report, failing the run; `inf` was shown as `infs`, marked a small test SLOW and suggested `large`; `nan` and negative durations were shown as durations. A duration that is not a finite, non-negative number (a bool included) is now dropped like a non-numeric one, and the valid durations next to it are kept, as floats
- Fix what the worker duration fix above left: three values no real run has were still stored by the xdist controller. A worker's `-0.0` was printed as `-0.0s` in the detailed report and `-0ms` in suggestion mode, and is now stored as `0.0`. A finite duration of any size was kept, so `sys.float_info.max`, `2**1023` or `10**308` (which a plugin that mocks the clock can put in `report.duration` on a worker) made the detailed report write a 372-character line, the JSON report `1.797e308` and suggestion mode suggest `large` with a 309-digit reason; a duration longer than `MAX_WORKER_DURATION_SECONDS` (a year; no test runs that long) is now dropped like the other bad durations. An entry whose node ID is not a str was kept in `sized_tests`, `unsized_tests`, `test_durations` and `test_outcomes`; an int node ID in `sized_tests` made the detailed report raise `TypeError` and fail the run. `merge_report_data` now skips such an entry in every part, as `merge_suggestion_data` already did
- Fix a socket wrapped with `ssl.SSLContext.wrap_socket()` bypassing the network blocker when it connects. `ssl.SSLSocket` subclasses the socket class bound when `ssl` was imported, not the patched one, so under `--test-categories-enforcement=strict` a small test could `connect()` or `connect_ex()` a wrapped socket (or `sendto()` it with `MSG_FASTOPEN`, which connects through TCP Fast Open) and still be reported hermetic. `SSLSocket.connect`, `connect_ex` and `sendto` are now patched while the blocker is active and get the same destination check as the patched socket: small tests block them, medium tests allow localhost only, and large/xlarge tests allow them. `deactivate()` and `reset()` restore them
- Fix `socket.gethostbyaddr()` and `socket.getfqdn()` bypassing the network blocker. Only `getaddrinfo`, `gethostbyname`, `gethostbyname_ex` and `getnameinfo` were wrapped, so a small or medium test under `--test-categories-enforcement=strict` could look up a non-loopback host through either and still be reported hermetic. Both now get the same host check: small tests may not call them, medium tests may resolve `localhost` or a loopback address only, and `getfqdn()` with no name (or `''`, `'0.0.0.0'`, `'::'`) counts as the local host. The lookup `getfqdn()` makes through `gethostbyaddr()` is not checked a second time, so a medium test's `getfqdn()` is not refused for the machine's own hostname, and a WARN-mode lookup is recorded once. Small tests that build an `smtplib.SMTP`, an `http.server.HTTPServer` or an `email.utils.make_msgid()` now report the `getfqdn()` lookup those make
- Fix `sendto()` and `sendmsg()` with a destination address bypassing the network blocker on every address family. A connectionless (`SOCK_DGRAM`) socket sends to the address it is given without calling `connect()`, so a small test under `--test-categories-enforcement=strict` could do `socket.socket(AF_UNIX, SOCK_DGRAM).sendto(b'x', '/dev/log')`, or send a UDP datagram to an external host, and still be reported hermetic. Both destinations now go through the same check as `connect()`: small tests block them, medium tests allow localhost and `AF_UNIX` only, and large/xlarge tests allow them. `sendmsg()` without an address (or with `None`) still sends to the connected peer unchecked, as `send()` does. A violation on a non-IP address no longer appends a port it does not have (`unix:/var/run/docker.sock`, not `unix:/var/run/docker.sock:0`; `NetworkAccessViolationError.port` is `None` for these), and its suggested fixes fit the address (a fake client and `@pytest.mark.medium` for a unix socket, `@pytest.mark.large` for other families) instead of HTTP mocking libraries and localhost. `SocketPatchingNetworkBlocker.reset()` now restores the four patched name resolvers, as `deactivate()` does
- Fix unix-domain (`AF_UNIX`) and other non-`(host, port)` socket addresses bypassing the network blocker. `connect()`/`connect_ex()` only checked tuple addresses, so a small test under `--test-categories-enforcement=strict` could connect to a socket path such as `/var/run/docker.sock` (or a Linux abstract-namespace name) and still be reported hermetic. Every address family is now checked: small tests block all of them, medium tests allow `AF_UNIX` (local IPC) and localhost IP only, and large/xlarge tests allow all. A violation on a non-IP address names it, e.g. `unix:/var/run/docker.sock` or `AF_NETLINK:(0, 0)`. `sendto()`/`sendmsg()` to an address on an unconnected socket were left unchecked here and are fixed in the entry above
- Fix the medium-test network allowlist accepting any host whose name starts with `127.` (e.g. `127.evil.attacker.com`). Under `--test-categories-enforcement=warn|strict` such a name passed the localhost check on `socket.connect`/`connect_ex` and on the patched DNS resolvers, so a medium test could resolve and connect off-box. `is_localhost()` now parses the host with `ipaddress` and accepts only `localhost` or a literal loopback address (127.0.0.0/8, `::1`, `::ffff:127.x.x.x`); the unused `LOCALHOST_HOSTS` constant is removed. Spellings that only the old prefix match accepted, such as `127.1` and `127.0.0.01`, are refused too
- Fix false `NetworkAccessViolationError` (`[TC001]`) for medium tests making local name-resolution calls. The resolver wrappers stringified their first argument as the host, so `socket.getnameinfo(('127.0.0.1', 80), flags)` was checked as the host `"('127.0.0.1', 80)"`, `socket.getaddrinfo(None, port)` as `"None"`, and a bytes host such as `b'localhost'` as `"b'localhost'"`, none of which counted as localhost. The host is now taken from the sockaddr for `getnameinfo`, a `None` host is treated as localhost, and bytes hosts are decoded. Small tests still may not call any resolver
- Fix the xdist controller crashing in `pytest_testnodedown` on a malformed worker suggestion payload. `merge_suggestion_data` now validates the payload the way `merge_report_data` does: it skips any entry with the wrong container type, missing keys, non-string values or node IDs, an unknown resource type, or a non-numeric execution time, and keeps the valid entries. Before this, those entries raised `AttributeError`/`KeyError`/`TypeError`/`ValueError`, or a bad duration was stored and broke suggestion generation later. `merge_report_data` now also ignores a top-level payload that is not a dict
- Fix suggestion mode (`--test-categories-suggest`) emitting suggestions in a different order on every run. `SuggestionCollector.generate_suggestions()` iterated a `set` of node IDs, whose order depends on per-process string hashing (`PYTHONHASHSEED`), so the `suggestions` array in `--test-categories-suggest-output` JSON and the per-group test lists in the terminal summary were unstable. Suggestions are now ordered by test node ID, and the terminal summary sorts tests within each group
- Fix configured distribution targets (`--test-categories-small-target`/`-medium-target`/`-large-target`, `--test-categories-tolerance` and the matching ini settings) being ignored. `pytest_configure` only resolved them when the session's distribution config was unset, but `PluginState` always starts with the default config, so distribution validation and every report used the 80/15/5 defaults
- Fix the JSON report's distribution `target` fields: they now come from the session's configured targets instead of the hardcoded defaults. The report no longer invents separate large (80%) and xlarge (20%) shares of the combined large/xlarge target. `large` and `xlarge` entries now report `"target": null`, and a new `large_xlarge` entry reports the combined count, percentage and target that distribution validation enforces
- Fix the medium-test external systems warning (`ExternalSystemsWarning`) never firing for the usual pattern of importing `docker` or `testcontainers` at the top of a test module or `conftest.py`, or inside a fixture. Those imports run during collection or fixture setup, before the detector's per-test `sys.modules` snapshot, so they were never "newly imported" and only the first test in a session doing a function-local import was warned. The detector now inspects the bytecode of the test function and of every fixture the test used (static, autouse, conftest and `request.getfixturevalue()` fixtures, and a fixture an override wraps) for imports of, or references to, these packages. It follows functions, classes and class instances defined in the same module, and `self.<attribute>` lookups in test classes, and still reports packages first imported during the test. Detection is best-effort, not complete: helpers imported from other modules, objects passed in as arguments, attributes of other objects, and `getattr`/`eval` indirection are not followed
- Fix the process blocker letting small tests create child processes through `os.posix_spawn`, `os.posix_spawnp`, `os.fork`, and `os.forkpty` (and so `pty.spawn` and `multiprocessing` contexts other than the patched `multiprocessing.Process`). These are now intercepted with the same STRICT/WARN semantics as `os.spawn*`; a spawn already reported by a higher-level entry point is not reported again by the primitive it uses underneath. The module docstring now lists covered and uncovered entry points accurately
- Fix the process blocker patching and restoring `ProcessPoolExecutor.__init__` and `_spawn_process` through the public name `concurrent.futures.ProcessPoolExecutor`, which the thread monitor rebinds to its own subclass while active. Whether the real class ended up patched depended on the order the two activated and released: a blocker activated while the monitor held the name patched only the subclass, so pools built from an earlier `from concurrent.futures import ProcessPoolExecutor` were not blocked, and a blocker released (`deactivate()` or `reset()`) before the monitor restored the subclass and left the real class patched for the rest of the interpreter. The blocker now pins the class from `concurrent.futures.process` at activation and patches and restores that object, so the order no longer matters

## v1.2.2 (2026-09-13)

### Fixed

- Fix `pytest_test_categories.__version__` reporting a stale hardcoded `1.0.0` instead of the installed package version. `__version__` is now derived from package metadata (`importlib.metadata.version('pytest-test-categories')`) so it always matches the version published to PyPI
- Fix false `FilesystemAccessViolationError` (`[TC002]`) for small tests using pyfakefs's `fs` fixture under `--test-categories-enforcement=strict`. pyfakefs rebinds `pathlib`, `os`, `shutil`, and `builtins.open` in every already-imported module, including this plugin's own filesystem adapter, so the blocker was patching pyfakefs's fake classes instead of the real filesystem and misreporting purely in-memory operations as violations. The blocker now detects an active virtual filesystem and stands its own enforcement down for the duration of that test. Verified safe for the function-scoped `fs` fixture; module/class/session-scoped fixtures and the manual `Patcher()` context manager remain open gaps (#256, #257) (#254)
- Raise `pytest` minimum version to `>=9.1.1` in `pyproject.toml` and update `uv.lock` for `pytest`, `pygments`, `virtualenv`, and `filelock` to resolve reported vulnerabilities (#248)
- Fix Dependency Security Scan workflow: scope production export with `--no-dev`, use `--save-json` for artifact generation, remove `|| true` masking, allow dev scan to report without blocking, and keep `safety check` (auth-free open-source DB) until a migration to an alternative scanner is completed (#248)
- Fix CI workflow: disable Codecov CLI integrity verification (`skip_validation: true`) because Codecov's published GPG key URL is no longer available, preventing coverage upload failures (#249)

## v1.2.1 (2026-03-03)

### Fixed

- Exclude coverage.py sqlite3 data files (`.coverage`, `.coverage.*`) from database hermeticity detection, preventing false `DatabaseViolationError` when running small tests under `coverage run` (#230)

### Added

- Comprehensive enforcement demo under `examples/enforcement_demo/` showing before/after patterns for writing hermetic small tests (#221)

## v1.2.0 (2025-12-23)

### Feat

- Add auto-categorization suggestions mode (#210)
- Add per-test performance baselines (#209)
- Warn on marker inheritance conflicts (#208)

### Fix

- resolve scheduled workflow failures

## v1.1.0 (2025-12-04)

### Breaking Changes

- **Strict filesystem blocking**: Small tests now block ALL filesystem access, including `tmp_path` and `tempfile`. Use `pyfakefs` or `io.StringIO`/`io.BytesIO` for in-memory file handling in small tests. (#195)
- **Fixed time limits**: Time limits are no longer configurable. They are fixed per Google's testing standards: 1s (small), 5min (medium), 15min (large/xlarge). (#189)

### Changed

- Remediation lists in violation messages now use bullet points instead of numbered lists for consistency (#196)

### Added

- CI, coverage, and downloads badges to README (#190)
- Enhanced PyPI package metadata for better discoverability (#191)
- Mocking libraries guide and enhanced quickstart examples in documentation (#192)
- Improved `pytest --markers` descriptions with constraint details

### Fixed

- Documentation inconsistencies referencing "allowed paths" after filesystem blocking was made strict

## v1.0.0 (2025-12-01)

### Highlights

This is the first stable release of pytest-test-categories, bringing Google's battle-tested testing philosophy to Python. The plugin enforces test timing constraints, resource isolation, and validates test size distributions.

### Added

#### Resource Isolation (Hermeticity)

- **Network isolation**: Block socket connections in small tests (#72, #74, #76)
- **Filesystem isolation**: Block pathlib, os, and shutil operations in small tests (#120, #132)
- **Process isolation**: Block subprocess calls in small tests (#133)
- **Database isolation**: Block common database connections in small tests
- **Sleep blocking**: Block time.sleep() in small tests to enforce fast execution (#118)
- **Hermeticity violation tracking**: Track and report violations in terminal output (#167)
- **JSON violation reports**: Include per-type hermeticity violation breakdown in JSON reports (#169)

#### Configuration

- **Configurable distribution targets**: Customize target percentages and tolerances (#165)
- **Enforcement modes**: Choose between `off`, `warn`, and `strict` enforcement

#### Reporting

- **JSON report export**: Machine-readable reports for CI/CD integration (#116)
- **Test size reports**: Basic and detailed terminal reports
- **Distribution validation**: Warn or fail when test pyramid is inverted

#### Parallel Execution

- **pytest-xdist support**: Full compatibility with parallel test execution (#131, #139)
  - Distribution stats aggregated correctly across workers
  - Test reports merged from all workers on controller
  - Timer isolation ensures no race conditions between workers
- **Comprehensive xdist edge case tests**: Validate behavior under various parallel scenarios (#164)

#### Documentation

- Comprehensive API reference with error codes and remediation guidance (#134, #147)
- User guide covering all isolation types (#144)
- Architecture documentation with design philosophy and ADRs (#145)
- Migration guide, common patterns, and CI integration examples (#146)
- IDE integration guide for PyCharm and VS Code (#137)
- Ecosystem integration guides for popular testing libraries (#154)
- Example project demonstrating best practices (#126, #138)

#### Developer Experience

- **Base test classes**: Inherit from `SmallTest`, `MediumTest`, `LargeTest`, or `XLargeTest`
- **External systems warning**: Guidance when medium tests use Docker/testcontainers (#119, #133)
- **Centralized error registry**: Consistent error codes with actionable remediation (#134)
- **Performance benchmarks**: Validated zero-overhead claims (<1% impact) (#127, #135)

#### Infrastructure

- World-class CI/CD with automated PyPI publishing (#21)
- Python 3.11, 3.12, 3.13, 3.14 support
- 100% test coverage enforcement
- Security audit completed (#136)

### Changed

- Plugin architecture refactored to hexagonal/ports-and-adapters pattern (#60)
- TestSize enum moved to dedicated types module

### Breaking Changes

- The plugin now requires session-specific state management
- `ViolationsSummary.hermeticity` changed from `int` to `HermeticityViolationsSummary` object with per-type breakdown

## v0.7.0 (2025-11-29)

### Added

- Add sleep blocking for small tests (#118)
- Add configurable time limits for test size categories (#117)
- Add JSON report export for CI integration (#116)

### Fixed

- Add Python 3.14 to release workflow test matrix

## v0.6.0 (2025-11-28)

### Fixed

- Add shell: bash to Verify plugin registration step
- Update __version__ to 0.6.0 in __init__.py
- Recategorize pytester tests from small to medium (#99)

## v0.5.0 (2025-11-28)

Initial public release with core functionality.

## v0.4.0 (2025-11-27)

### Added

- Network blocking integration with pytest hooks (#76)
- NetworkBlockerPort adapters for network isolation (#74)
- NetworkBlockerPort interface for network isolation (#72)
- CI/CD infrastructure with automated PyPI publishing (#21)
- Test distribution validation and statistics tracking
- Timing validation for test categories
- Warning for tests without size markers
- Error for multiple size markers in tests
- LARGE and XLARGE test size categories
- Basic pytest plugin for test timing constraints

### Fixed

- Remove auto-approve step from dependabot workflow (#33)
- Remove conflicting CodeQL workflow (#31)

### Changed

- Convert plugin.py to pure orchestration layer (#60)
- Move TestSize enum to types module
