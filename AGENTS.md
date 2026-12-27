# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. It is the one home for setup, the `just` recipes (every one of them, with
what it runs), the development workflow, testing (the integration recipe and its rate limit), code style and the pull
request process. This file adds only what agents need beyond it: generator directives, test-harness invariants, Discogs
API quirks, releasing, and the git rules agents follow.

## Project Overview

A modern, typed Python SDK for the Discogs API. Supports both sync (`Discogs`) and async (`AsyncDiscogs`) clients with identical APIs. Built on httpx2 and Pydantic.

## Parallel Sessions

Never run `just test-integration` while other agent sessions work on this repository in parallel: they share the token's
rate limit and would fail each other with 429. The default `just test` mocks HTTP and is safe to run concurrently.

## Architecture

### Async-First, Generate Sync

Never edit `_sync/`: edit only `src/discogs_sdk/_async/`, then run `just generate-sync`
([CONTRIBUTING.md](CONTRIBUTING.md#async-first-architecture)). `just sync-check` fails on a stale `_sync/`. What the
generator renames, rewords and copies verbatim is in [`scripts/generate_sync.py`](scripts/generate_sync.py).

Code that differs between the clients goes in a branch directive:
```python
if True:  # ASYNC
    await asyncio.sleep(delay)
else:
    time.sleep(delay)
```
The sync code keeps only the `else` branch, or nothing when there is no `else`. Generation fails, leaving `_sync/`
untouched, unless:

- `# ASYNC` is on the `if True:` line, and `_async/` has no other `if True:`
- A directive that is the only statement in the body of a function, class or other compound statement has an `else`
- A docstring both clients share has no `async def`, `async with`, `async for` or `await` in its prose; word it so it
  holds for both. Only code samples may use them: literal blocks (after `::`), doctest lines and double-backtick inline
  literals. Markdown fences and single backticks do not count

Where the clients need different docstrings, follow the docstring with a directive whose `else` holds only the sync
one:
```python
async def no_cache(self) -> AsyncGenerator[Self]:
    """Async docstring."""
    if True:  # ASYNC
        pass
    else:
        """Sync docstring."""
```
The wording rule then applies to the sync docstring, not the async one. Such a directive anywhere but directly after a
docstring fails generation.

### Shared Base (`_base_client.py`)

Both clients inherit URL building, header construction, auth and retry calculation from `BaseClient`.
`raise_for_response` accepts only 2xx and maps other statuses to exceptions for both clients and the OAuth helpers.
Keep automatic redirects off in `_send()`, even for injected clients: a second hop could repeat a write or spend
a request outside the caller's budget.

### Request Budgets and Pacing

Keep attempt accounting in `_send()`. Serve cache hits and refuse cache-only misses before waiting or charging.
Check the budget before waiting, wait for the longer of the retry delay and the client's pacing window, then sign
OAuth requests afresh. Run `before_send` after any wait and request construction, immediately before the charge.
If it raises, neither charge nor send that attempt. Just before each send, retries included, charge all enclosing
budgets for that client atomically or none. A wait never authorizes a retry.

Once all calls drawing on a budget finish, their `RequestEvent.attempts` must sum to `budget.used`. A refused
first attempt emits `refused` with zero attempts. A refused retry or a budgeted call interrupted after a
charged attempt emits one `network` event for the call. Preserve the original failure as the cause of a refused retry.
See [Request budgets](docs/errors-and-retries.md#request-budgets) and [Observability](docs/observability.md).

### Lazy Loading

`.get(id)` and sub-resource accessors (`.rating`, `.stats`, `.releases`) send no request. A sync data attribute
read or an async `await` resolves the proxy. A shared async fetch uses the first awaiter's context and budget.
Cancelling one waiter must not stop another's fetch. When all waiters cancel, stop the fetch at a current or
subsequent pacing wait, not during an ordinary retry delay. See [Concurrency](docs/concurrency.md).

### Resource Pattern

Resources inherit from `AsyncAPIResource` (or `SyncAPIResource`), which provides `_get_list()`, `_post()`, `_put()`, `_delete()`, `_post_file()`, `_get_binary()`. A resource whose constructor takes only the client and a username or a release ID inherits `UserScopedResource` or `ReleaseScopedResource` from the same module instead of repeating that constructor. A cacheable `GET` whose body the SDK parses passes a `parse` callable to `_send()` (as `_get_list()`, lazy proxies, the paginator and `user.identity()` do), so the body is validated before it is cached and on every cache hit.

API conventions: `.get(id)` for fetch, `.list()` for paginated lists, `.create()` for POST/PUT, `.update()` for POST, `.delete()` for DELETE.

Build optional query parameters and body fields with `omit_falsy()` or `omit_none()` (`_base_client.py`), which keep the order of their keyword arguments. Most list filters (`page`, `per_page`, `sort` and the like) use `omit_falsy()`, so `0` and `""` are left out and the existing defaults apply. Writes, search and the order list (where `archived=False` is a real value) use `omit_none()`, so `False`, `0` and an empty string are sent. Keep each call site's rule when changing it, and keep required fields outside both.

Every caller-supplied value in a request path, `int` ids included, goes through `path_segment()` (`_base_client.py`), which percent-encodes it with `safe=""` and rejects the empty string, `"."` and `".."`. Store the raw identifier on resources and proxies and encode where the path is built, so a chained sub-resource encodes it exactly once.

### Cache Age and Invalidation

Keep `cache_max_age()` separate from expiration. Read the entry and its age together with `get_with_age()`.
Never infer storage time from the reader's TTL or renew it on a hit. An age limit rejects an old or undated
entry for this lookup only: do not delete it or fall back to it on failure. Report the rejection on the call's
single `RequestEvent`, even when a send follows or a budget refuses it.

Use `client.clear_cache()` or the same `clear_fenced()` path as a successful write. Calling the backend's `clear()`
directly lets a read already in flight put stale data back. Clients using the same SQLite file coordinate clears
within one process, not across processes. After a successful async write, finish the clear attempt before propagating
cancellation. See [Caching](docs/caching.md).

### Pagination

`search()` and paginated `.list()` methods return `AsyncPage`/`SyncPage` iterators. Collection folders and fields
return plain lists. During iteration, update the buffer, metadata and links only after the whole page parses.
Follow `next` even across empty pages. Drain the buffer before stopping, and never restart an exhausted iterator.
Keep `fetch()` independent of iteration. See [Pagination](docs/pagination.md).

### Models

Pydantic `BaseModel` with `extra="allow"`. Uses `Literal` types over `Enum` for forward compatibility. Located in `src/discogs_sdk/models/`.

Every model derives from `SDKModel`, which keeps the mapping it was validated from in `raw`, so a normalized value
(a renamed key, a parsed timestamp) never hides what the API sent. Type a timestamp field as `Timestamp`
(`models/_timestamp.py`), never `str` or `datetime`; see "Timestamps Come in Several Shapes" below for what it
assumes.

### Auth

Three modes: personal token, consumer key/secret, OAuth 1.0a. Only `None` lets a constructor argument fall back to
the environment. An explicit `""` raises `ValueError`; an empty environment variable counts as unset. OAuth helpers
live in `src/discogs_sdk/oauth.py` (public API).
Keep credential precedence in `_select_credentials()`, shared by `BaseClient` and `resolve_auth_mode()`.
The resolver returns only the mode and must not build an HTTP client.

Env vars: `DISCOGS_TOKEN`, `DISCOGS_CONSUMER_KEY`, `DISCOGS_CONSUMER_SECRET`, `DISCOGS_ACCESS_TOKEN`, `DISCOGS_ACCESS_TOKEN_SECRET`.

### Error Hierarchy

`DiscogsError` > `DiscogsConnectionError` | `CacheMissError` | `CacheError` | `RequestBudgetExhaustedError` | `DiscogsAPIError` > `RateLimitError` | `NotFoundError` | `ForbiddenError` | `AuthenticationError` | `ValidationError`

## Test Harness

How to run the tests is in [CONTRIBUTING.md](CONTRIBUTING.md#testing). The invariants the harness enforces:

- Mock HTTP with the `respx_mock` fixture from [`tests/conftest.py`](tests/conftest.py) (routes relative to
  `BASE_URL`); never redefine it per file. A test that needs its own router, or one with `assert_all_called=False`,
  enters `mock_router(...)` from `tests/conftest.py`, never `respx.mock`
- Every router must pass `using="httpcore2"`, which `mock_router` does. Outside pytest (an ad-hoc script, a REPL), also
  `import pytest_httpx2` before `respx.mock(using="httpcore2")`. Miss either and respx silently patches nothing, so
  requests reach the real API. Inside pytest, an autouse fixture aborts the run before the first test when the
  `httpcore2` mocker is not registered, as when the `pytest-httpx2` plugin is missing or disabled
- Use `route.respond(...)` for a fixed response. Where a response object is needed (sequences, callbacks or reuse),
  build it with `respx.MockResponse(...)`, never `httpx2.Response(...)`. `side_effect` must raise `httpx2.*` errors,
  never `httpx.*` ones. The `KLUDGE:` in `tests/conftest.py` says why and when to drop `respx.MockResponse`
- Shared payload factories in `tests/conftest.py` (`make_release()`, `make_artist()`, etc.)
- Async tests in `tests/async/`, sync tests in `tests/sync/` (both hand-maintained). Tests of shared, client-agnostic
  code (`BaseClient`, `build_oauth_header`, the exceptions) live once in `tests/`, not in both trees
- A new simulated service or cache double that twin files share, or one extracted from copies in both trees, goes in
  [`tests/doubles/`](tests/doubles/__init__.py). Doubles already shared from `tests/conftest.py`, such as `SpyCache`,
  stay where they are. Only client-independent parts go there: client construction, calls, awaits, concurrency
  controls and assertions stay in each tree. Share definitions, never state: a test builds its own server, cache and
  exception
- A test added to one tree needs a twin with the same file, class and function name in the other.
  `tests/test_sync_async_parity.py` fails on any test without one, unless its `ALLOWED` list exempts it with a
  reason (await-only behaviour, the tasks/threads pairs, tests of shared models). It also fails on an allow-list
  entry that is no longer needed
- `tests/test_examples_behavior.py` runs `examples/collection.py`, `marketplace.py`, `database.py` and
  `advanced.py` as scripts under a strict respx router and pins every request they send as
  `(method, path, body)`, once with only a token set, where they must send nothing but reads, and once with
  `DISCOGS_EXAMPLE_WRITES=1`. Changing a request in one of them, or adding or dropping one, means updating
  its routes and expected sequence there. A write in an example runs only under `WRITES` (that variable set to
  `1`), prints what it changes before it runs, and removes whatever it creates that can be removed, from a
  `finally` when other steps run in between. The tests enforce that a run without the variable sends only reads
  and that a failed edit still sends its cleanup. They check the database example's output for missing counts and
  prices. Review still checks that each write states its change first
- `tests/test_doc_examples.py` runs every ` ```python ` block in README.md and `docs/**/*.md`, in order, one
  namespace per document (pre-seeded with `client = Discogs(token="test")`), under a strict respx router with
  home and the working directory in a temporary directory. `DOC_ROUTES` there lists the routes each document's
  examples request; register a route only for a request an example actually sends (an unread lazy proxy sends
  none). A failure names the file and line. Skip a block only with `<!-- doc-test: skip (reason) -->` on the line
  right before its fence
- Tests load a script from `scripts/` with `load_script()` from [`tests/script_loader.py`](tests/script_loader.py),
  whose docstring explains its flags. Pass `register=True` only for a script that defines dataclasses or that a script
  loaded in the same test module imports by name. A test that monkeypatches a script loads it unregistered and without
  `reuse`
- `pytest-asyncio` with `asyncio_mode="auto"` — no need for `@pytest.mark.asyncio`
- Integration tests marked with `@pytest.mark.integration`, excluded by default
- `.github/workflows/integration.yml` runs the live suite weekly (and on manual dispatch),
  authenticated with the repository secrets. A scheduled failure opens (or comments on) an issue
  labelled `integration-failure` that names each failed job and step. GitHub disables cron workflows
  after 60 days without repository activity, so re-enable it if the repo goes quiet
- The live suite never resets the account. These rules keep the owner's data safe, and each stop is a skip locally and
  a failure on GitHub Actions. [`tests/integration/conftest.py`](tests/integration/conftest.py) and
  [`test_wantlist.py`](tests/integration/test_wantlist.py) document the mechanics and the one uncovered window;
  [`tests/test_integration_safety.py`](tests/test_integration_safety.py) checks the rules against mocks
  - **Cleanup:** each writing test removes what it created in a `finally` block, and marks everything it creates (the
    exact folder names in `TEST_FOLDERS`, `WANT_MARKER`) so the *next* run reclaims what a killed run left
  - **Destination:** writes stay in the suite's own scratch folder, never folder 1 (Uncategorized)
  - **Ownership:** never touch a folder of another name, an exact-name folder holding a release the suite never adds
    there, or an untagged want: they are the owner's
  - **Folder sweep:** stop before the first deletion if an exact-name folder holds such a release, or lists a copy
    without an `instance_id`
  - **Wantlist:** add the want only after a page-by-page scan proves it absent. Stop before any write if the want is
    there untagged, if the listing reports no count, or if the scan does not find the want and is incomplete: a page's
    number, size, count or page total is missing, inconsistent or, for the size, not positive; a page lists more wants
    than its size; a next link is absent before the last page or present on it; or the distinct wants listed do not
    match the count. A tagged want is reclaimed even when the pages disagree
- To stub `eventually()`, patch the `time` name in `tests/integration/conftest.py`, as the autouse fixture in
  `tests/test_integration_safety.py` does, never `time.sleep` by dotted path, which replaces it process-wide

## Design Decisions

The "Design principles" section of README.md states what the SDK may normalize, which calls it may combine, and
that it never invents data or depends on undocumented API behaviour, in endpoint methods and helpers alike. Check every
new feature against it. A helper (async source in `_async/_helpers.py`, shared result types in `_helpers_types.py`)
is reached only through `discogs_sdk.helpers`, never exported from `__init__.py`; its docstring links the principles
section, and states any assumption its result rests on.

### Field Aliases

Where the Discogs API uses inconsistent or cryptic field names (`uri150`, `anv`, `catno`, `extraartists`, etc.), models use clean Python names with `Field(validation_alias="api_name")`. Both names work for deserialization; attribute access uses the Python name. See the "Field naming" table in `docs/models.md`.

### No Auto-Expansion of Embedded Objects

Embedded objects like `SubLabel`, `ArtistCredit`, and `LabelCredit` stay minimal — they contain only what the API returns inline. They do **not** auto-fetch the full resource. This is deliberate: hidden HTTP calls are dangerous given the 60/min rate limit. Users who need the full object use `client.labels.get(sublabel.id)` explicitly, which is consistent with the SDK's lazy-loading contract (no HTTP until you ask for it).

## User Docs

- The user guide lives in `docs/`, one page per topic, indexed by `docs/README.md`. README.md keeps the pitch,
  features, comparison, installation, a short quick start, the design principles and a "Documentation" section
  linking every page. The two indexes list the same pages, in the same order, with the same descriptions;
  `tests/test_doc_consistency.py` fails when they differ
- Each rule a caller must know (lazy loading, async proxies, pagination cost, retries, writes, caching, field names)
  is stated in full once, under "Behaviors to know" in `docs/getting-started.md`. README.md's "Behaviors to know"
  keeps one sentence per rule linking there, and the skill's rules keep the actionable instruction and link its
  `references/`. The rules snippet in `docs/ai-agents.md` and the `rules` in `context7.json` are short hand-written
  lists: every item of each must carry the key phrases of exactly one rule in `RULES` in
  `tests/test_doc_consistency.py`, and every rule there must appear in both. Add or drop a rule in both lists and in
  `RULES` together
- Pages render on GitHub as plain Markdown: CommonMark plus GitHub alerts (`> [!NOTE]`), no docs generator and no
  generator-specific syntax. Pages link to each other relatively; README.md links to them by absolute URL
- `tests/test_doc_links.py` checks without network I/O that every local link in README.md, `docs/`, the packaged
  skill, AGENTS.md and CONTRIBUTING.md (and every absolute `blob/main/` or `tree/main/` URL into this repository, plus
  `blob/v<project.version>/` for a release version) names an existing file and, with a `#fragment`, an existing
  heading. Moving a section means rewriting the links into it
- Examples use Nine Inch Nails data and show both clients wherever their behaviour differs
- Every Python block is executed by `tests/test_doc_examples.py`, one namespace per page; a page sets up its own
  `client` rather than relying on one from another page
- The vendored API reference lives in `reference/discogs_api/`, never under `docs/`
- `context7.json` tells [Context7](https://context7.com) to index README.md and `docs/` only, and its `rules` tell
  agents which library this is. `excludeFiles` replaces Context7's default list, so keep the defaults in it. Each rule
  is at most 255 characters. Validate a change with
  `uvx check-jsonschema --schemafile https://context7.com/schema/context7.json context7.json`
- The package ships an agent skill (the [library-skills](https://library-skills.io/create/) convention) at
  `src/discogs_sdk/.agents/skills/discogs-sdk/`. `SKILL.md` is hand-written and its Python blocks run in
  `tests/test_doc_examples.py`. `references/` is generated by `just generate-skill-refs` from the docs pages listed in
  `PAGES` in `scripts/generate_skill_refs.py`: never edit it by hand. Regenerate after editing one of those pages and
  after every version bump (the release recipes do it), since links into the other pages are pinned to
  `v<project.version>` for a release version and to `main` for a development one; `just qa` and the CI
  quality job check them (the `skill-refs-check` hook). The generator rewrites only bare inline links
  (`[text](target)`), so copied pages use no other link form. A new reference goes in `PAGES` and gets a line in
  `SKILL.md`; the release checks (`scripts/check_distributions.py`, `scripts/check_installed_package.py`) add
  their own path prefixes to `SKILL_FILES`, which `generate_skill_refs.py` derives from `PAGES`

## Discogs API Documentation

The official Discogs API documentation is available locally in `reference/discogs_api/` as Markdown files. This directory is git-ignored for copyright reasons, and it sits outside `docs/` so that a docs build pointed at `docs/` can never pick it up. Use these files as a reference when implementing or verifying API endpoints, request/response shapes, and query parameters.

Refresh it with `just update-api-docs`, which runs
[discogs-api-reference](https://github.com/jmfontaine/discogs-api-reference) to fetch
the official reference and report drift. Because the directory is git-ignored, an
overwrite is irreversible, so writing is opt-in: the default run and `--check` only
report, `--diff` prints the unified diffs, and `--write` is required to replace the
local files. After a refresh, `just endpoints-coverage` checks the new examples against `tests/documented_payloads.py`
([CONTRIBUTING.md](CONTRIBUTING.md#endpoint-coverage)).

## Discogs API Quirks

### Rate Limits

- 60 requests/min. Every request must carry credentials: one without is rejected with 401 (`AuthenticationError`).
- Rate limit window is a moving average over 60 seconds; resets after 60 seconds of inactivity.
- The SDK retries reads on 429 using the standard `Retry-After` header (seconds or HTTP-date). A valid value above
  `MAX_RETRY_AFTER` (60s, not configurable) is never slept through: the error is raised at once. Invalid values
  (negative, `nan`, `inf`, garbage) fall back to exponential backoff.
- Call `_record_ratelimit()` for each live response, even before a retry or when a response hook raises
  `HTTPStatusError`. Only a full set of three headers updates `client.ratelimit`, but a 429 or a zero remaining
  count alone can trigger [opt-in pacing](docs/errors-and-retries.md#pacing). Never emit a separate event per
  retry. Report the number of sends and the last attempt's rate limit, not the client's last known value.
  A hook's `HTTPStatusError` propagates without a retry and emits an event only inside a budget.

### Release Stats and Price Suggestions

`tests/integration/test_subresources.py` checks what Discogs sends. An authenticated release stats response contained
only `is_offensive` (a boolean). Both `num_have` and `num_want` were absent. Treat that as an observation, not a
model requirement. Check `raw` again if the live test fails.

For price suggestions, read `conditions` to send the request. A successful `{}` means no suggestions. The test
account has no seller settings and stays that way, so Discogs answers it with a specific 404. The test pins that
exact 404 and skips, locally and on GitHub Actions; any other 404 fails it. No price payload is checked live; the
mocked cases in `tests/test_integration_payload_checks.py` cover the payload, the skip and unrelated 404s.

### User-Agent Required

The Discogs API silently returns empty responses if no `User-Agent` header is sent. The SDK sets one automatically.

### Auth Capability Matrix

| Credentials | User-scoped access |
|---|---|
| Consumer key/secret only | No |
| Personal token | Yes (token holder only) |
| Full OAuth | Yes (any authorized user) |

Consumer key/secret alone does **not** grant access to user-specific resources (marketplace orders, private collections, wantlists). Only a token or full OAuth does.

Every mode gets the same rate limit and image URLs. `auth_mode` `"none"` remains for an injected `http_client` that
authenticates itself; with no credentials at all Discogs answers
`401 {"message": "You must authenticate to access this resource."}`.

### Collection Folder Semantics

- Folder 0 = "All" (read-only, cannot add releases to it)
- Folder 1 = "Uncategorized" (default destination)
- Folders 0 and 1 cannot be renamed or deleted
- Custom folders must be empty before deletion

### Adding a Want Takes Nothing but the Release ID

`PUT /users/{u}/wants/{release_id}` discards the `notes` and `rating` it documents, while `POST` on the same path
(`wantlist.update()`) stores them, so `Wantlist.create()` takes only `release_id`. The evidence is in its docstring
(`_async/resources/wantlist.py`).

### Writes Are Not Read-Your-Own

A successful write, deletes included, is not immediately visible to the next read, so anything that reads one back
has to poll. The measured lag and the polling helper are in `eventually()` (`tests/integration/conftest.py`).

### Timestamps Come in Several Shapes, Some Without an Offset

`Timestamp` makes each timestamp field an aware `datetime`, reads a
value sent without an offset as `America/Los_Angeles` time, and stores the fixed offset in force then, never a
`ZoneInfo`. That zone is an **assumption** Discogs does not document: the measurements behind it, and when to
revisit it, are in the header of `models/_timestamp.py`. `docs/models.md` describes the behaviour for users.

### Marketplace Listing Edit Restrictions

Only listings with status `For Sale`, `Draft`, or `Expired` can be modified. Sold listings cannot be edited — they must be re-created as new listings.

### 403 Mapped to ForbiddenError

Authenticated requests that lack permission (e.g., accessing another user's private collection) raise `ForbiddenError`.

## Releasing

Publishing is fully automated via CI. The `publish.yml` workflow triggers on `v*` tag push.

Between releases, `main` carries a PEP 440 development version, `X.Y.Z.devN`, which sorts below `X.Y.Z`, so a build
from `main` never passes for the release. The version changes only through the recipes below, each from an up-to-date,
clean `main` (they fetch `origin/main` and refuse to go on unless `HEAD` is that commit and the tree is clean). The two
that change the version create a `release/v<version>` branch, set the version in `pyproject.toml` and `uv.lock`,
regenerate the skill references, commit, push and open the pull request.

1. Run `just release-prepare`. It sets the release version, `X.Y.Z.devN` minus its `.devN`; pass another `X.Y.Z` to
   release that instead (`just release-prepare 0.8.2` for a patch while `main` is on `0.9.0.dev0`). The references'
   links now name the `vX.Y.Z` tag. Merging the pull request (squash) is the go/no-go point
2. Run `git checkout main && git pull --ff-only`, then `just release`. It refuses any version but a plain `X.Y.Z`
   and an existing tag, then creates a signed tag, pushes only the tag, and monitors the workflow
3. Run `just release-next`, which refuses unless the `vX.Y.Z` tag is on `origin`. It sets the next minor development
   version, `X.(Y+1).0.dev0` (`just release-next patch` or `major` for the others), and the references' links name
   `main` again. Squash-merge the pull request

The workflow's first job, the tag guard, fails the run before anything is built unless `project.version` in
`pyproject.toml` is a plain `X.Y.Z` (the pattern `just release` enforces), the tag minus its `v` equals that version,
and the tagged commit is an ancestor of `origin/main`. A tag pushed by hand for a development or pre-release version,
or for a commit that is not on `origin/main`, publishes nothing. GitHub runs the workflow file of the tagged commit, so
a tag on a commit older than one of these checks runs the guard as it was then, without that check.

The push is the point of no return: once the tag exists, the recipe refuses to run again. If it fails after pushing,
do not rerun it; it says how to find the publish run (the justfile recipe describes its polling).

The workflow builds the distributions once and publishes those exact files. Before upload it runs every job in
ci.yml, by calling that workflow: QA, the test matrix, the tests against the declared dependency floors (`lowest`),
`scripts/check_distributions.py` (archive contents) and `twine check --strict` (metadata), then installs the built
wheel into a clean environment on the oldest and newest supported Python and runs the whole test suite against it,
and installs the sdist on the newest. Publishing uses PyPI Trusted Publishers (OIDC); the `pypi` GitHub environment
must exist on the repo.

After PyPI accepts the release, the workflow requests a refresh of the default branch on Context7.
Set the `CONTEXT7_API_KEY` Actions repository secret to an API key from the teamspace that owns the library.
A missing key or a failed request produces a warning without failing the release. To retry, refresh the
[Context7 library](https://context7.com/jmfontaine/discogs-sdk) manually, not by rerunning the release.

A release cannot be replaced once uploaded. If a broken version reaches PyPI, yank it there (project
page or the upload API — there is no `pip yank`), then release the fix as the next patch:
`just release-prepare X.Y.(Z+1)` once `main` is on a development version, or `just release-next patch` first if it is
still on `X.Y.Z`.

## Key Conventions

- `.python-version` pins an exact CPython release (`3.13.16`). Local `uv run` and every single-version CI job
  (quality, build, integration) read it; only the test matrices float. `generate_sync.py` output
  depends on the patch release, since `ast.unparse` changes between them, so bump the file deliberately and
  run `just generate-sync` in the same commit
- Workarounds that are knowingly less than ideal carry a `KLUDGE:` comment stating what is wrong and what
  removes it. Grep for `KLUDGE` to find them; do not add one without a removal condition
- `pyproject.toml` requires `pydantic>=2.14` on every Python: 2.14 is the first release with Python 3.15 wheels.
  Keep pydantic a single entry: a second, marker-scoped one makes Dependabot rewrite the first and break the lock
  (the comment there links the upstream bug)
- Dead-code analysis runs through `scripts/check_dead_code.sh`, which pins the tool and its interpreter;
  every caller (the `dead-code` recipe and the pre-commit hook) invokes that script rather than `deadcode` directly
- `.pre-commit-config.yaml` is the one list of fast checks: the git hooks, `just qa` and the CI quality job all run
  it, so a new check goes there as a hook. Python tools run as `local` hooks through `uv run`, so `uv.lock` is their
  only version source (except dead code, pinned by its script); Dependabot's `uv` updates and `just deps-update` move
  them
- Every `uses:` in `.github/workflows/` names a full commit SHA followed by its release tag as a comment
  (`actions/checkout@<sha> # v7.0.1`); Dependabot's `github-actions` updates rewrite both. Pin a new action the
  same way, to the SHA of a version tag, never a branch
- CI installs with `uv sync --locked` and exports the wheel jobs' test stack with `uv export --locked`, so a
  `pyproject.toml` dependency change without `uv lock` in the same commit fails the build. Only the `lowest` job
  re-resolves, on purpose (`--resolution lowest-direct`)
- Pushing a change under `.github/workflows/` needs the `workflow` scope on the `gh` token: agent sessions
  push over HTTPS through `gh auth git-credential`, even though `origin` is an SSH URL, and GitHub rejects such a
  push without that scope. `gh auth status` lists the scopes; `gh auth refresh -h github.com -s workflow` adds it
- All public API exports go through `src/discogs_sdk/__init__.py`
- How to add a resource or a model is in [CONTRIBUTING.md](CONTRIBUTING.md#adding-a-new-resource)
- `py.typed` marker present (PEP 561) — the package is typed
- `examples/` contains runnable usage examples: `quickstart.py`, `authentication.py`, `database.py`, `collection.py`,
  `marketplace.py`, `advanced.py` and `async_usage.py`
- All examples in docs, README, docstrings, and `examples/` must use Nine Inch Nails related data (artist 3857, release 352665, master 3719, label 647 Nothing Records, etc.)
- README.md is the PyPI long description, and PyPI leaves relative links broken, so every link and image in it is
  absolute (`https://github.com/jmfontaine/discogs-sdk/blob/main/<path>`, `tree/main/<dir>` for a directory) or an
  in-page anchor. `tests/test_doc_links.py` fails on any other target
- Run `git` commands directly, never with `git -C`
- Never commit on `main`. Work starts on a branch named as [CONTRIBUTING.md](CONTRIBUTING.md#submitting-a-pull-request)
  describes; a version bump goes on `release/v<version>`, created by the [release recipes](#releasing). Either way it
  lands through a pull request
- Finished work is committed, pushed and opened as a pull request without asking first.
  Stop for input only when a decision needs the user
- `main` rejects force pushes and deletion (ruleset "Protect default branch") and takes only squash merges of signed,
  verified commits ([CONTRIBUTING.md](CONTRIBUTING.md#what-to-expect)). Merge with `gh pr merge <n> --squash`, or, for
  a stack, `gh stack merge --yes --squash` run with no number from a worktree that has the stack checked out (a bare
  number is read as a stack number before a pull request number)
- `CI passed`, the `ci-passed` job in `.github/workflows/ci.yml`, is the only required status check. It needs every
  other job in that workflow, so a job added there must be added to its `needs`; no ruleset change is required

## Shared Workflow

This repository follows the shared workflow: the `github-workflow` skill's repository
setup describes its GitHub settings, rulesets, labels and templates. Those settings are
managed as code outside this repository; change them there, never with `gh api` or the
GitHub web UI.

### Deviations From the Shared Workflow

- **Extra label `integration-failure`.** The scheduled live-API workflow opens or
  comments on an issue with it, so failures stay visible without anyone relaying them.
