# External collector plugins

Drop third-party or local collectors here. This directory is listed in
`config/collectors.yaml` → `discovery.plugin_paths`, so every `*.py` file or package
(with `__init__.py`) is imported and each concrete `app.collectors.base.Collector`
subclass it defines is registered automatically. Files starting with `_` are ignored.

Rules (see `CLAUDE.md` and `docs/architecture.md`, ADR-012):

- public, legitimate sources only; no login, scraping behind access controls or ToS violations;
- return `Finding` objects; never write to PostgreSQL/Neo4j;
- emit only `OBSERVED` or `DERIVED` provenance, with `Evidence` attached;
- read API keys only through `deps.api_key` (declared via `api_key_env`), never hardcode them;
- add tests with mocked HTTP (`respx`) — never hit real APIs in tests.

Errors and the network (ADR-026):

- call `raise_for_status_mapped(response)` and let it raise: whether a status is retried follows the
  `retry.retry_on_status` list of `config/collectors.yaml`, with no code in the plugin;
- raise `TargetInputError` when the TARGET is at fault (unparsable input, answer too large). It is not
  retried and does not count against the collector's circuit breaker; other permanent errors do;
- if the host you contact comes from the user (a URL, a domain you connect to), go through
  `deps.network_guard` (`guarded_get`, or `resolve_public` for sockets): only public addresses may be reached;
- a body you only need the start of: send `extensions={STREAM_BODY: True}` and use `read_capped`.

Data types and the Exposure Score (ADR-029 (3)):

- `data_types` lists every `FindingType` the collector may emit (`validate_output` rejects any other);
- `echo_types` (optional, default empty, must be a subset of `data_types`) lists the types the collector
  ALWAYS emits as an echo of its input (the phone the user typed, the literal IP of a URL). Mark those
  findings with `metadata.origin = "user_seed"`: they never score;
- the rest (`data_types − echo_types`) are its *discoverable* types: when the collector succeeds in an
  investigation, the exposure rules over those types count towards that investigation's maximum (and its
  coverage). If a type is only sometimes an echo, or you are in doubt, do NOT declare it: it then counts.

Built-in collectors live in `backend/app/collectors/builtin/`.
