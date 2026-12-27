# Changelog

These pages describe `main`. Released versions remain available through
[GitHub releases](https://github.com/dariuszpanas/iperf3-lib/releases) and
[PyPI](https://pypi.org/project/iperf3-lib/).

## Unreleased

- [Compare TCP socket buffers and stream counts](guides/sweeps.md#choose-tested-tcp-settings)
  with repeated, randomized measurements. Buffer sweeps use a new v2 archive.
- [Compare saved sequential v2 histories](guides/regressions.md) for changes in
  median throughput and the fraction of measured time below a service threshold.
- Export a sequential plan directly to v2 JSON with
  [synchronous and async writers](guides/trials.md#export-a-sequential-plan-as-v2-json),
  including partial results after interruption.
- Compare TCP sender intervals, receiver throughput and endpoint CPU from
  [paired client and server artifacts](guides/analysis.md#pair-tcp-endpoints-offline).
- Count the exact UTF-8 size of typed live events without building a second
  frame. Queue admission rechecks mutable payloads against the byte limit.
- Group interval positions once when evaluating multi-stream balance.
  The original interval indexes remain visible in diagnostics and evidence.
- Preserve client results when JSON servers repeat their target bitrate in the
  embedded server start, including during streaming.
- Correct duration-weighted percentile selection at exact time boundaries.
  Interval-based stream balance now enforces the sample minimum per stream.
- Match integer reporting intervals to native float observations for new
  adaptive UDP experiments while preserving archived decisions.
- Reject fixed client port ranges that would overflow across streams or
  directions before starting traffic.
- Preserve plan timeout and cleanup evidence for integer subclasses such as
  `IntEnum`. Drain admitted peers if a concurrent task factory cancels submission.
- Reuse report model metadata and move final async plan snapshot validation
  and copying off the event loop.

## 0.4.2 — 2026-11-02

Published on [PyPI](https://pypi.org/project/iperf3-lib/0.4.2/) and as
[GitHub release v0.4.2](https://github.com/dariuszpanas/iperf3-lib/releases/tag/v0.4.2).

- Verify `address_family` from observed socket endpoint literals in
  `raw["start"]["connected"]`, populating `effective["address_family"]` as
  `"ipv4"` or `"ipv6"` and treating `requested["address_family"] == "auto"` as
  compatible with verified IPv4/IPv6 connections across client results,
  artifacts, sweeps, and adaptive UDP experiments.
- Accept `ipaddress.IPv4Address | ipaddress.IPv6Address` for
  `ClientConfig.server` and `Literal["tcp", "udp", "sctp"]` strings for
  `ClientConfig.protocol` in static type checking while normalizing to
  `Protocol`. Declare explicit `__all__` exports across all public submodules.
- Validate `TestResult` in-memory invariants (`version`, `protocol`,
  `direction`, `reporting_role`) before artifact serialization, enforce
  control-character and RFC 6901 JSON Pointer checks across artifact,
  assessment, sweep, and concurrent report deserializers, preserve
  `bytes_per_second` in `TrialAssessmentReport` text summaries, and include
  `start_time_unix` in Prometheus exporter completeness checks.
- Reuse first-pass observation dictionaries in adaptive UDP summaries, skip
  unconditional `ctypes.util.find_library` subprocess probes when `IPERF3_LIB`
  or standard Linux loader names succeed, switch worker parent-child pipes to
  binary I/O with direct UTF-8 `bytes` JSON parsing, validate live-event
  payloads in a single pass, and add a `/proc` fallback for `WaitPID` in
  `docker-entrypoint.sh`.
- Publish the [API and schema stability policy](reference/compatibility.md#compatibility-deprecation-and-archive-policy),
  add tagged release documentation snapshot links (`v0.2.0`–`v0.4.1`), and
  align architecture, design, and contributor documentation with the `0.4.x`
  codebase.
- Route documentation-only pull requests and pushes away from the native Docker
  matrix while preserving the required `ci` check, static/unit gates, and full
  native coverage for code, workflow, and release paths. Align preview `uv`
  provenance checks and stricter `ty` keyword-argument typing.

## 0.4.1 — 2026-10-12

Published on [PyPI](https://pypi.org/project/iperf3-lib/0.4.1/) and as
[GitHub release v0.4.1](https://github.com/dariuszpanas/iperf3-lib/releases/tag/v0.4.1).

- Make the packaged README independent of publication timing. The immutable
  0.4.0 description incorrectly calls 0.4.0 unreleased; a repository-only edit
  cannot update that PyPI description.
- Reject temporary publication-status claims in wheel and sdist descriptions
  before sealing release artifacts, and require the final README to pass this
  check before candidate qualification.
- No changes to the Python API, native execution, dependency requirements or
  result formats.

## 0.4.0 — 2026-10-11

Published on [PyPI](https://pypi.org/project/iperf3-lib/0.4.0/) and as
[GitHub release v0.4.0](https://github.com/dariuszpanas/iperf3-lib/releases/tag/v0.4.0).
The project retains Beta maturity; 0.4.0 is an ordinary package version.

Upgrading from 0.3.0? Read the [0.4.0 migration guide](guides/migration-0.4.md)
for async behavior changes, application customizations, and saved-report readers.

- Preserve sequential plan history when an application's task factory rejects
  a trial. Close rejected trial and live-event coroutines without starting a
  worker, and allow fresh event streams from the same client or server.
- Recommend patched libiperf 3.22 for deployment. Retain 3.19.1 only as the
  compatibility baseline; see the [security policy](security.md).
- Move the default/latest libiperf endpoint from 3.21 to 3.22, retaining the
  3.19.1 minimum and historical native fixtures. Qualify 3.22 result evidence
  without changing report schemas; the native release includes upstream
  security and cleanup fixes.
- Add standard-GIL Python 3.15 final support to stable CI, native integration,
  and installed wheel/sdist release qualification with both libiperf endpoints.
  Require CFFI 2.1.1 or newer on Python 3.15 for its
  [Python 3.15 ABI compatibility fix](https://github.com/python-cffi/cffi/releases/tag/v2.1.1),
  while retaining the CFFI 2.0 minimum on older Python versions. Keep Python
  `>=3.12` and the shared `py3-none-any` wheel. Retain the earlier Python
  3.15.0rc3 preview workflow as a manual historical diagnostic.
- Qualify expanded lifecycle, plan, adaptive and live-event behavior from the
  exact retained release wheel and sdist. Require a complete verified smoke and
  lifecycle receipt set before publication and retain its qualification index.
- Add owned typed live-event streams through `Client.events()` and
  `Server.events_once()`, retaining complete-result access and awaiting cleanup
  after consumer abandonment or cancellation. Separate native measurement time,
  callback arrival, flow association, and wrapper terminal status.
- Move native JSON parsing and result assembly outside C callbacks. Bound
  copied payloads, queued bytes, retained evidence, and consumer delivery;
  distinguish capture loss from progress loss and mark lossy minimum-version
  reconstruction incomplete. Existing `NativeEvent` and report schemas remain
  unchanged.
- Add exploratory bounded adaptive UDP experiments with explicit admission
  limits, confirmation measurements, retained non-monotonic and failed
  observations, and standalone reports of tested operating points.
- Preserve bounded observed events when a sequential async trial encounters a
  worker crash, transport failure or another execution exception. Keep completed
  artifacts and unstarted trials in the history, and retain both event and
  unencodable-result diagnostics in JUnit. Existing v2 archives and fields remain
  unchanged; earlier strict readers must be upgraded for new exception records
  carrying events.
- Add opt-in bounded concurrent plans with worker and aggregate target-rate
  admission limits, endpoint and caller-resource exclusion, per-cell ordering,
  and cleanup-safe multi-worker cancellation. Standalone schema-v3 reports retain
  reservation and overlap histories. This mode requires zero pauses and rejects
  fixed client ports; sequential APIs and v1/v2 reports remain unchanged.
- Add owned sequential `arun_plan` execution with an overall deadline, cleanup-safe
  cancellation, retained completed artifacts, bounded interrupted-trial events
  and explicit unstarted records. Add strict standalone plan-execution-v2 JSON,
  text and JUnit reports while preserving assessment-v1 and sweep-v1 contracts.
- Version and bound isolated worker messages, validate session identities and
  ordering, retain readiness receipts, and require clean output shutdown before
  returning a completed result. Reserve control capacity under event overload;
  reject oversized results explicitly.
- Protect isolated Linux workers with a parent-death signal before loading the
  native library. Qualify worker lifetime and cancellation from installed wheels
  and sdists across the supported Python/libiperf matrix.
- Always isolate `Client.arun()` and propagate cancellation through client/server
  worker cleanup, including repeated cancellation and completion/deadline races.
  Preserve synchronous execution and cooperative `Server.stop()` behavior.
- Report unconfirmed process cleanup through `IperfCleanupError`, retaining
  ownership until the worker is reaped. Active callbacks still delay API return.
- Async methods use the built-in worker path instead of overridden synchronous
  methods; setup errors follow existing worker exception semantics.
- Simplify the public documentation and navigation; keep maintainer procedures
  and detailed design notes in the repository.
- Allow the Kubernetes/Grafana example to use the chosen kubeconfig context.

## 0.3.0 — 2026-09-27

Published on [PyPI](https://pypi.org/project/iperf3-lib/0.3.0/) and as
[GitHub release v0.3.0](https://github.com/dariuszpanas/iperf3-lib/releases/tag/v0.3.0).

### Expanded native controls and worker execution

- Add typed client controls and `ServerConfig` for local address/device binding,
  address family, source ports, transport tuning, count termination, pacing,
  payloads, connection policies, authentication and server policies. The
  [option reference](reference/native-options.md) maps all flags from the two
  supported native versions, including application-owned CLI concerns.
- Execute expanded controls, MPTCP and streaming through an isolated Python/CFFI
  worker using libiperf's public parser. Basic client configurations retain the
  direct native path; no `iperf3` executable is required by the worker.
- Add explicit execution timeouts and typed parent-side events with bounded
  delivery, drop accounting and independent final-result retention.
- Return normalized server results and expose sequential result callbacks;
  preserve the concise address/port constructor and cooperative stop behavior.
- Preserve expanded request metadata and native getter receipts while keeping
  passwords outside configuration/artifact metadata. Existing artifacts with
  the original configuration fields remain readable.

### Finite experiments and assessments

- Add [finite parameter sweeps](guides/sweeps.md) with preflight budgets, recorded cell order,
  per-cell warm-ups and measured trials, shared sequential execution, and full
  failure retention. Verify declared axes and native rate allocations before
  qualifying receiver medians or explicit method/direction comparisons.
- Add strict sweep-v1 reports preserving every artifact, setting check and
  exclusion; validate frozen selection and arithmetic without rerunning analysis.
- Add finite sequential trial plans with detached native settings, explicit
  admission budgets, warm-up runs, between-run pauses, retained failures and
  unstarted records, and no hidden retries.
- Add median bytes/time assessments with minimum sample counts, retained
  baselines, explicit compatibility policies and absolute/relative tolerance.
  Separate performance acceptance from execution success and provide pure CI
  classification plus strict report-v1 JSON, text and JUnit output.

### Configuration intent and capability evidence

- Add explicit per-stream/aggregate-per-direction rate intent, exact SI unit
  parsing, native allocation provenance, and sequential admission estimates.
  Preserve the original request in an artifact extension and record the resolved
  low-level config separately from verified native settings.
- Add capability reports separating wrapper coverage, ABI declarations, native
  symbols, tested environments, and supplied execution evidence. Offline import
  and reports do not load libiperf; legacy capability flags remain lazy.

### Measurement analysis

- Add duration-weighted interval stability, measured bytes/time throughput,
  stream balance/scaling, explicit comparison policies and directional asymmetry.
- Preserve qualified TCP seconds/bytes and endpoint process CPU evidence with
  exact provenance in the artifact-v1 format published with 0.3.0.
- Keep omissions, coverage gaps, unqualified producers and insufficient data
  explicit. Analysis uses the standard library and does not execute benchmarks.

### Canonical results and artifacts

- Replace Pydantic runtime models with standard-library dataclasses and explicit
  `ClientConfig` validation. Runtime dependencies now consist of CFFI.
- Add normalized directional flow and interval models alongside the original
  native JSON, execution metadata, and a `to_dict()` helper.
- Add strict version-1 JSON artifacts with producer identity, portable import,
  explicit legacy snapshot conversion, configuration evidence, structured
  diagnostics, per-stream summaries, and interval bytes/duration/warm-up state.
- Snapshot and revalidate configuration before each client run. Preserve native
  failure JSON and record observed UTC and monotonic timing separately from
  estimates derived from saved native output.
- Qualify both reporting endpoints across TCP, UDP, and SCTP directions and
  warm-up intervals. Keep mixed UDP stream summaries unattributed and mark
  unsupported SCTP retransmission values unavailable on qualified native versions.

### Operational metrics and result correctness

- Add a dependency-free Prometheus renderer and atomic textfile writer.
- Emit each Prometheus metric family's metadata once, group its samples, and
  reject reserved caller labels and duplicate samples. Preserve existing files
  on failed atomic replacement.
- Read libiperf's native `bidir` flag so simultaneous bidirectional runs retain
  both flows. Keep the `bidirectional` spelling compatible and reject conflicts.
- Preserve missing throughput and interval boundaries as `None`, retain measured
  zero values, and omit unavailable Prometheus measurements. Keep reverse
  summary directions consistent and diagnose ambiguous bidirectional stream
  mappings. Saved native errors and incomplete output no longer appear successful.
- Add a [Kubernetes/Grafana example](guides/grafana.md) with
  native JSON-to-metric comparison and success/failure freshness checks.

### Development tooling

- Add installed-package checks and retained wheel/sdist artifacts to release CI.
- Reuse a stable staging directory for local Docker validation.
- Refresh development dependencies and use current stable uv in CI and Docker.
- Adopt YAGA commit, workflow, repository, and source/test-change policies here.
- Add a Zensical documentation site with GitHub Pages deployment and link checks.

### Migration from 0.2.0

The [dedicated migration guide](guides/migration-0.3.md) gives API substitutions,
strict-input examples, and separate paths for native JSON, Pydantic dumps,
development snapshots, and versioned artifacts.

Pydantic APIs such as `model_dump()`, `model_validate()`, and Pydantic validation
errors are no longer provided by these models. Use dataclass constructors,
`Result.to_dict()`, or `dataclasses.asdict()` as appropriate. Configuration
validation raises `TypeError` or `ValueError`; unsupported native features raise
`UnsupportedFeatureError` when applied. Numeric strings and booleans are not
accepted as integer configuration values. See [configuration](reference/configuration.md).

`SumStats.bits_per_second` and interval boundaries can now be `None` when
native measurements are absent. Check for `None` before arithmetic. The
legacy `summary_mbps` property still falls back to `0.0` when unavailable,
but it preserves a genuine zero instead of skipping to another endpoint.
Saved native errors and empty/incomplete documents produce failed results.
Applications importing bidirectional JSON without reporting-endpoint evidence
can pass `reporting_role="client"` or `"server"`; unproven stream direction
is reported as `"unknown"` with diagnostics.

`Result.to_dict()` is a new unversioned dataclass snapshot helper, including
native JSON. Use the [artifact API](guides/artifacts.md) for durable storage.
`artifact_from_legacy_dict()` imports only the documented historical development
snapshot shape; published Pydantic dumps need an explicit migration preserving
their original outcome. Timing is new since published 0.2.0. Saved native JSON
keeps inferred completion separately in `execution.timing`; Prometheus freshness
requires an observed completion event. Unverified completion fields in older
development snapshots remain estimates after conversion.

## 0.2.0 — 2026-07-22

- Correctly apply and verify TCP, UDP, and SCTP selection.
- Fix server bind-address handling, lazy-load libiperf, and keep JSON output out
  of the host process's stdout.
- Validate native option limits and reject unsupported MPTCP and streaming JSON.
- Add Python 3.14 and libiperf 3.21 support, refreshed dependencies, reproducible
  CI/release tooling, and stronger native integration coverage.

This release uses Pydantic configuration and result models. See the
[tagged README](https://github.com/dariuszpanas/iperf3-lib/blob/v0.2.0/README.md).

## 0.1.0

- Initial CFFI ABI wrapper for libiperf clients and servers.
- Pydantic configuration/results and asynchronous convenience methods.
- Docker compatibility tests and PyPI release automation.
