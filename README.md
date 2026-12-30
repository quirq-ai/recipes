# recipes

Part of **quirq infra** ("qq"), quirq-ai's CI/CD system for repos in any language. This repo holds
one **adapter** per target kind, found by one loader. An adapter is the only place in quirq infra
that may name a language, a build tool or a test runner.

**Chromium counterpart:** the recipes in `chromium/tools/build` and the `recipes-py` engine that runs
them. As there, the core says *what* to do with a target and the recipe says *how* for its kind.

## How it works (v0)

- A repo's manifest (`infra/repo.toml`, owned and parsed by `quirq-ai/sync`) lists typed targets.
  Each target has a `kind`, such as `python-service`, `pytest` or `node-app`. The list of kinds lives
  in `quirq-ai/infra-config` (`config/kinds.toml`).
- One loader resolves a kind to its adapter. An adapter implements some of the capabilities `fetch`,
  `build`, `test`, `package`, `run`, `deploy`, `bench` and `fuzz`, and the optional `vendor`. A
  capability it does not implement is a declared state, not an error: a docs site simply has no `test`.
- **`vendor` (V1-SYN-01, optional).** Downloads a target's dependencies into
  `{out}/vendor/<target>/`, with their licence files and a `vendor.json` report (`qq-vendor/1`: per
  package its name, version, source (`index`, or `vcs` for a git dependency), SPDX licence or null when the metadata does not say it plainly, every
  licence statement as written, its files with their sha256, and its licence files; plus what it
  carries for others: licence files and metadata of vendored packages inside it, its SBOMs
  (`.dist-info/sboms/`) with the licences they state, and its compiled libraries). Name and version
  come from the file name, and the metadata counts only when it is the distribution's own (a wheel's
  one top-level `.dist-info/METADATA`, an sdist's one top folder and `PKG-INFO`) and names the same
  package; nothing is written outside the package's own licence folder; a file of an unknown type is listed with a note. Each run empties
  `dists/` and `licenses/` first. It runs alone, without `fetch` or `build`, and still makes the
  target's `.qq/venv`. **Downloading a source distribution runs its build code with the job's
  environment: run `vendor` with no secrets in it.** A kind without `vendor` prints "missing" and
  exits 0. quirq-ai/sync builds the
  mirror bundle from it and leaves out, and lists, every package whose licence is not on the
  allowlist. With `QQ_VENDOR_DIR` set to an unpacked bundle, `fetch` installs from it alone and asks
  no package index: pip runs `--isolated --no-index --no-cache-dir` (with `PIP_CONFIG_FILE` and
  `PIP_FIND_LINKS` emptied for the pip that installs build backends), after a check, with pip's own
  requirements parser, that neither the requirements nor the bundle's packages name a link that is
  not a git repo or a local file. Hashes are checked only where the requirements carry
  `--hash`; the mirror records each file's sha256. A git dependency is never mirrored: a build fetches it from its own repo at
  the pinned commit, so a build with the registries blocked still needs GitHub for it. infra-config's `kinds.toml` need not list `vendor`; `check-kinds` notes it.
- A capability turns a target into **actions**, shaped like the REAPI `Action`: a command, an input
  root digest, platform properties and an environment, producing output digests, an exit code and
  test results (JUnit XML). The same action runs locally, on a GitHub Actions runner, or later on a
  remote executor (`quirq-ai/remote-build`).
- Each action runs in a process group of its own. A timeout, or a cancel of `qqrecipes execute`
  (SIGTERM from a cancelled CI job, Ctrl-C, Ctrl-\\, or SIGHUP from a closed terminal), sends the
  group SIGTERM, waits up to 20 s, then sends SIGKILL; a second signal during that wait kills at
  once. Two consequences: a SIGKILL to the caller's own group (`timeout -s KILL`) no longer reaches
  the action, so signal qqrecipes with TERM instead; and an action has no controlling terminal, so
  anything that opens `/dev/tty` (a password prompt) fails rather than asks.
- `--out` (default `.qq/out`) may not be the repo, contain it, or hold files git tracks; such a
  folder is refused before anything is written.
- The adapters are meant to replace the `interim` commands in infra-config's `kinds.toml`. Product
  CI does not run them yet: the workflows infra-config generates still run those `interim` commands.

## The contract

```python
from qqrecipes import loader
from qqrecipes.contract import Adapter, Service

class MyKind(Adapter):                       # qqrecipes/adapters/my_kind.py, for kind "my-kind"
    kind = "my-kind"
    toolchain = "some-toolchain"             # a toolchain name from infra-config kinds.toml
    def build(self, target, ctx):            # one method per capability it implements
        return [self.action(target, ctx, "build", "compile", ["{toolchain:some-toolchain}tool", "build"])]

ADAPTER = MyKind()

loader.load("my-kind").capabilities()     # {"fetch": "missing", "build": "implemented", ...}
```

- **Loader.** `loader.load(kind)` imports `qqrecipes.adapters.<kind with - as _>` and returns its
  `ADAPTER`. Nothing registers adapters: adding a kind adds a module and edits no core file. A kind
  with no module is `AdapterNotFound`; an adapter that fails to import raises, so a broken install
  never looks like a missing kind.
- **Actions.** `Action` carries the command, the input root digest (every file matched by the
  target's `srcs` and its deps' `srcs`), environment, declared outputs, the pins of the toolchains
  it uses, and where it writes JUnit XML. `Action.digest()` is the cache key. Commands hold
  placeholders such as `{toolchain:NAME}` and `{out}` that the executor resolves, so the digest is
  the same on every machine of the same platform. The key also holds the platform and a
  fingerprint of the recipes code. An action on a toolchain the manifest doesn't pin by a real
  digest (absent, or an all-zero placeholder) is never cacheable, and `results.json` marks a run
  not cacheable when it used the tool on PATH because no `--toolchain` root was given. The
  examples' pins are still placeholders, so their actions are never cacheable. Caller `QQ_PROPERTY_*` settings reach a command
  only through the action's env, so they are part of the key.
  A `srcs` glob that matches no file is an error, not an empty input.
- **Benchmarks.** `bench` returns a service action with a `Bench` spec (`params.bench`: measure
  `startup` or `latency`, paths, samples, warmup). The executor starts the service, measures,
  tears it down, and writes the raw samples and summary metrics, each with a unit, to
  `{out}/bench/` plus one JUnit case. quirq-ai/perf stores them as Results (V0-PRF-01).
- **Results.** Every action leaves JUnit XML. A step that writes none (a typecheck, a build) gets a
  one-case report from its exit code, so the result sink (V0-TST-01) sees every step.
- **Core stays agnostic.** Only `src/qqrecipes/adapters/<kind>` may name a language or tool.
  `tools/agnostic_guard.py` fails CI otherwise, and CI checks that every adapter implements exactly
  the capabilities infra-config's `kinds.toml` lists for its kind.

```sh
qqrecipes kinds                                     # adapters and their capabilities
qqrecipes plan test --repo PATH [--json]            # the actions, without running them
qqrecipes execute test --repo PATH [--toolchain python=ROOT]   # run them here; results in .qq/out
qqrecipes check-kinds --infra-config PATH           # adapters agree with kinds.toml
```

`execute` runs actions on this machine; `quirq-ai/remote-build` holds the executor interface
(V0-RBE-01), which nothing calls yet. `depot`'s `qq build` and `qq test` (V0-DEP-03) run the same
plan through this package. Manifests are read only
through `qqsync`, pinned by commit in `pyproject.toml`.

Plan and every v0 item: [quirq-ai/infra-config](https://github.com/quirq-ai/infra-config),
`docs/plan.md` and `docs/v0.md`.

## v0 status

| Item | What | PR | State | What CI proves today |
|---|---|---|---|---|
| V0-REC-01 | Adapter contract and loader | #2 | merged | unit tests, agnosticism guard, adapters match infra-config `kinds.toml` |
| V0-REC-02 | `python-service` and `pytest` adapters | #3 | merged | xo-space's full pytest suite runs through the adapters |
| V0-REC-03 | `node-app` adapter (Next.js) | #4 | merged | innernet installs and typechecks through the adapter (it has no tests) |
| V0-REC-04 | Property tests in `test` | #5 | merged | a planted bug in each kind is caught, in this repo's presubmit only; product CI does not run recipes yet |
| V0-REC-05 | `deploy` to a canary test environment | #6 | merged | both examples, xo-space and innernet deploy, pass their probes and are torn down on the CI runner |
| V1-REC-02 | `static-docs` adapter | #18 | merged | the example and wiki (at a pinned commit, with `tests/fixtures/wiki.repo.toml`) build, pass the link check, deploy and pass their probes |
| V1-REC-01 | `container-image` adapter | #20, #21 | merged | the example builds as a two-platform OCI image and deploys; xo-space's image (at a pinned commit, with `tests/fixtures/xo-space-image.repo.toml`) builds and deploys. Replacing xo-space's publish workflow is the next step, in xo-space and infra-config |
| CI/CD 34 | `go-module` adapter | #25 | merged | lan's `cli` and `server` modules (at a pinned commit, with `tests/fixtures/lan.repo.toml`) fetch, build and pass `go vet`; lan has no `_test.go` files yet, so `go test` runs nothing and its JUnit holds no cases |

All of this runs in this repo's presubmit, not yet in the gate. xo-space and innernet are checked
out at pinned commits and read through `quirq-ai/sync`'s fixture manifests, not their own
`infra/repo.toml` (both repos have one now, but this presubmit does not read it). Toolchains come from
GitHub's setup actions at the pinned versions, not yet from `quirq-ai/toolchains`.

## Adapters

| Kind | Capabilities | Toolchain | Notes |
|---|---|---|---|
| `python-service` | fetch, build, run, deploy, bench, vendor | python | venv in `.qq/venv` from the pinned CPython; build byte-compiles srcs; run/deploy emit a service action for `params.entry` listening on `$PORT` (`params.port_env`), which `deploy` starts and probes (V0-REC-05); bench times start-up (`params.bench`, V0-PRF-01) |
| `pytest` | fetch, test, vendor | python | installs `requirements-dev.txt`; writes JUnit XML to `{out}/junit/<target>.pytest.xml` |
| `static-docs` | build, deploy | none (its builder and checks run on node) | builder `npm` (`npm ci --ignore-scripts`, `npm run build`, site in `params.site`, default `dist`) or `none` (the files are the site); then an offline link check: every href and src in the site's HTML (and, with builder `none`, every Markdown link too) must name a file in the site, under `params.base`, and a site with no page fails; JUnit in `{out}/junit/<target>.links.xml`. Deploy serves the site with a small GET-only static server on 127.0.0.1 that serves nothing outside the site (symlinks resolved) and no dot-path, and probes it. No `package` or `test`: a broken link fails the build |
| `container-image` | build, package, deploy | none (docker and buildx from the machine) | `qq_container.py`, on a docker-container builder of its own (`qq-recipes`, created if missing and left with its cache; `docker buildx rm qq-recipes` removes it): build exports every `params.platforms` image as an OCI tarball to `{out}/image/<target>.oci.tar` with its digest in `<target>.digest`, the action's declared output; package pushes that digest to `params.image` (a registry host is required) by digest only, with no tag, refuses to push if a rebuild from the cache gives another digest, and writes `IMAGE@sha256:...` to `<target>.ref`, with the caller's registry login; deploy loads the image's manifest for this machine (its config checked against the tarball), publishes `params.container_port` (given as `$PORT`) on 127.0.0.1 only and probes it, removing the container and the local image on teardown. The context never includes `.qq` or the output folder; an output folder that is the context itself, holds files git tracks, or has characters an ignore rule would read as a pattern is refused. Timestamps come from `SOURCE_DATE_EPOCH`, so a digest is reproducible when the Dockerfile's own steps are (the example is; xo-space's apt and pip steps are not). Nothing is cached |
| `go-module` | fetch, build, test | go | one target per module (`params.dir`, default `.`); fetch checks the Go on PATH is exactly the pinned version (`1.27.5`; a manifest that pins less is refused) and runs `go mod download`; build is `go build -o /dev/null` (compiles, writes nothing); test is `go vet` (`params.vet`, default true) then `go test -json` through `qq_gotest.go`, which writes JUnit to `{out}/junit/<target>.go.xml`, compiler errors included. Every command runs with `GOTOOLCHAIN=local` and `GOFLAGS=-mod=readonly`; build and test also with `GOPROXY=off`, so only fetch reaches the network. A module that requires others must commit its go.sum |
| `node-app` | fetch, build, test, run, deploy, bench | node (bundles pnpm) | `pnpm install --frozen-lockfile`; build runs the `build` script; test runs `typecheck` (or `tsc --noEmit`), then vitest with JUnit or the `test` script; run/deploy use `next start`; bench times GETs of `params.bench.paths` once it is up (V0-PRF-01) |

**Property tests (V0-REC-04).** Hypothesis (Python) and fast-check (TypeScript) tests run as
ordinary tests in `test`, deterministic and time-boxed: the pytest adapter loads its
`qq_hypothesis` plugin (derandomized, no example database, 100 examples, no per-example deadline,
unless the repo picked its own profile), and the node-app adapter runs vitest with fast-check
configured globally (seed 42, 100 runs, 5 s per property). A property cut short by its time limit
passes with fewer runs, so a slow runner explores less. `QQ_PROPERTY_*` variables override the
bounds (and so change the action key); the test action's timeout bounds the whole run. `tools/check_planted_bug.py` plants an
input-handling bug in an example and checks a property test catches it; CI runs it for both kinds.

**Deploy (V0-REC-05).** `qqrecipes execute deploy` builds each target, starts its service action
on a free port in the canary test environment, waits until its ready path answers (below HTTP 500), runs its HTTP probes
(status below 400 passes) and always tears it down, killing the whole process group. Ready and
probe paths must start with a single `/`, and readiness and probes follow redirects only within the deployment. Start and
each probe are JUnit test cases; `results.json` records the deployment. v0's only backend is
`local`: on GitHub, the Actions runner. `qqrecipes execute run` starts a service and keeps it up.
CI deploys and probes both examples, xo-space and innernet.

infra-config's `kinds.toml` also lists `gatsby-site`, `python-package` and `npm-app`,
which have no adapter yet (`qqrecipes check-kinds` notes each one).

Each adapter's docstring lists its `params`. `examples/` holds small repos that CI builds and tests
through the adapters, and CI also runs xo-space's pytest suite and innernet's build and typecheck through them.

## Working here

See [AGENTS.md](AGENTS.md). Run the checks with `python -m pytest`.

## Licence

Apache-2.0; see [LICENSE](LICENSE).
