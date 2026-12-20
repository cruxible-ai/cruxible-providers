# cruxible-provider-runtime

## In plain terms

This is the shared library every Cruxible provider package depends on. A
**provider** is an add-on package that does one kind of work for Cruxible
(fetching web pages, converting documents, running statistics), and each task
it offers is an **operation**. This library is the plumbing between Cruxible
and those packages. It reads a package's description of its operations, sets
up an isolated Python environment for it, runs one operation per process,
passes in credentials safely, enforces time and output-size limits, and
records which network addresses the run contacted.

It has no operations of its own. You do not install it directly: it arrives as
a dependency of whichever provider package you install. You work with it
directly only if you write a provider, and then mostly through
`cruxible_provider_runtime.provider_api` (shown below).

What gets installed: `pydantic`, `packaging` and `pyyaml`. There are no
optional extras.

Terms used below: a **Contract** is the declared shape of an input or output; a
**refusal** is a typed "no" an operation returns instead of a result, with a
code saying why; a **Line** fixes which installed provider build Cruxible uses
for a given step.

## Reference

The support library every [Cruxible](https://github.com/cruxible-ai/cruxible)
provider package is built on. Apache-2.0.

A Cruxible provider is one Python package with its own committed lock, a
package-side manifest, a `registration.json` declaring its typed operations
(the capabilities each serves, and copies of the Contracts each accepts and
returns), and one or more entrypoints serving them (`web.fetch`, `doc.to_markdown`, …).
Cruxible runs it out of process, on an exact build an operator accepted through
governance. This library is both halves of that contract: the small surface a
provider implements, and the machinery the executor uses to resolve,
materialize, verify, invoke and record it.

## How Cruxible uses it

Operators never install providers ad hoc. A governed install —
`cruxible provider install <package>` — resolves the package's lock (embedded in
its wheel) for an explicit platform, fetches each locked wheel from a pinned
index and checks its hash, materializes an isolated environment, seals it under
its digest, and proposes the Provider build as an ordinary change. Every later
run is bound to that accepted build and refuses if anything has drifted: the
manifest, the lock, the environment.

## Identity

Three identifiers, deliberately separate:

- **`implementation_digest`** — the track-record key. It covers the entrypoint
  and the provider distribution's own sha256, and it is the same whichever
  backend runs the provider. Which operation a run executed is recorded beside
  it (`operation`, `operation_signature_digest`), because one entrypoint may
  serve several operations.
- **`materialization_digest`** — one environment pin per backend and platform:
  locally, the hashed *resolution* of the package's lock (not the lock file's
  bytes) plus the root distribution's identity; in a container, the image digest.
- **`protocol_version`** — the transport envelope version, recorded in receipts
  and in neither digest, so an executor upgrade does not split track records.

## What it owns

| Module | Responsibility |
|---|---|
| `provider_api` | The provider-facing surface: `ProviderRunContext` in, `ProviderResult` out |
| `derive` | `@derive`: a plain function as a pure operation, with its input fields as parameters and its Capture inputs read for it |
| `capture_view` | `CaptureView`, a read-only, digest-checked view of a Capture input; `derived_capture`, the wire for a document a pure operation computes |
| `single_file` | Single-file providers: discover a module's derives and build its schema-3 `registration.json` and manifest, from Python or the command line |
| `manifest` | The package-side manifest schema. Unknown fields fail closed. |
| `artifact` | The governed Provider artifact payload and its digest |
| `protocol` | The run context and result envelope, and `protocol_version` (2.0: one operation of one build per run) |
| `operations` | The typed operation declaration a registration carries (description, source, the capabilities it serves, Contracts, effect, refusals), Contract pins, and the operation signature digest |
| `canonical` | Canonical JSON and domain-tagged digests |
| `digests` | `implementation_digest` and `materialization_digest` |
| `resolution` | Lock resolution for an explicit marker environment, including per-implementation extras |
| `index` | Artifact fetches from pinned indexes: no redirects, hash-checked, cache-only when air-gapped. Core's installer uses it at install; the stub registry's local backend uses it at bind |
| `cache` | The sealed, permission-checked, atomically-renamed materialization cache |
| `secrets` | Credential delivery over an inherited descriptor, and redaction |
| `budget` | Out-of-process wall-clock and output-size enforcement |
| `egress` | Endpoints declared versus endpoints actually contacted |
| `registration` | Data-only `registration.json` (schema 3) reader and writer; verifies the manifest, the operations, their entrypoints and that `declares` carries exactly the shapes they reach, without executing provider code; `write_registration` rewrites `declares` to that closure |
| `registry` | A **stub** registry standing in for Cruxible core, for conformance tests |
| `backends` | The two backend kinds (`local_env`, `container`) and their injected drivers |
| `binding`, `execute` | Bind and invoke |
| `child` | The provider-side process harness |
| `container_entry` | The image's entry shim: a memory-backed secret in, an inherited descriptor out |
| `testing` | Fakes, so that no conformance test needs a network or a container engine |
| `errors` | The runtime's own closed refusal codes, and the operation-refusal exception |

Every runtime path fails closed: an unexpected condition raises a `RefusalError` carrying
a machine-readable `RefusalCode`, never a bare exception and never a silent
fallback.

## The provider-facing surface

```python
from cruxible_provider_runtime.errors import decline
from cruxible_provider_runtime.provider_api import ProviderResult, ProviderRunContext


class Implementation:
    operations = ("plane.operation",)

    def __call__(self, context: ProviderRunContext) -> ProviderResult:
        if not context.input.get("text"):
            return ProviderResult.refused("empty_text", "nothing to work on")
        return ProviderResult.ok({"result": ...})
```

An entrypoint declares the operations it serves; `context.operation` names the
one this run executes, and the harness refuses (`undeclared_operation`) a run
for an operation the entrypoint does not declare. A refusal code is the
operation's own — declared under `refusals` in `registration.json`, each with a
detail Contract — never one of the runtime's `RefusalCode` values, which are
reserved for the runtime's machinery. `raise decline(code, message, **detail)`
gives the same refusal from deep inside a call.

`ProviderResult.ok(output, incomplete_captures=[...])` names out-Contract
`list<capture<...>>` fields the output is missing members of (a page that
failed to fetch, say). It travels in the result envelope's generic field of the
same name, and only on an `ok` result.

Runtime codes come from runtime machinery only. A `RefusalError` raised by
provider code — while its module is imported, its object constructed, its
`operations` read, or during the call — or a runtime code returned in a
`ProviderResult`, is reported as `provider_protocol_violation` naming the stage: a provider cannot report a budget breach, a cache
failure or an undelivered credential on its own say-so. The executor also
refuses an envelope carrying a runtime code outside the few the child harness
produces (`HARNESS_REFUSAL_CODES`). A condition only the provider can detect —
an engine its environment lacks, a model file that misses its pin — is an
operation refusal it declares.

Credentials arrive already resolved in `context.secrets`, keyed by ref. Endpoints
are recorded through `context.egress.record(url)`. Budgets are in
`context.budgets` so a provider can report against them, but they are enforced
around the process rather than inside it.

## A provider in one file: `@derive`

A pure operation, which computes a document from its input and nothing else,
needs no class, no package directory and no hand-written registration:

```python
"""Triage: summarize a fetched advisory."""

from cruxible_provider_runtime import CaptureView, derive


@derive(
    "triage.summarize",
    serves="triage.summarize",
    input_contract="triage.input@1",
    output_contract="triage.output@1",
)
def summarize(source: CaptureView, max_items: int = 5) -> dict:
    """Summarizes the advisory's top findings into one document."""
    findings = source.json()["findings"][:max_items]
    return {"summary": source.derive({"findings": findings})}
```

- **Declared once.** `@derive(name, *, serves, input_contract, output_contract,
  description=None, may_truncate=False, refusals=None, capture_inputs=())` is
  checked when the function is defined, against the model a registration is read
  with. The effect is always `pure`; a derive has no endpoints, secrets or
  extras to declare. The description defaults to the docstring's first
  paragraph.
- **Parameters are input fields, by name.** A parameter with a default may be
  absent; `**fields` receives the fields nothing else names (other fields are not
  passed). There is no run context: a pure operation depends on its input alone.
- **Capture inputs arrive as `CaptureView`s.** A parameter annotated
  `CaptureView`, `list[CaptureView]`, `Sequence[CaptureView]` or
  `tuple[CaptureView, ...]` (each optionally `| None`), or named in
  `capture_inputs`, gets the wire core sent checked (base64, `byte_length`,
  `bytes_digest`) and handed over as a view: `raw_bytes`, `text`, `json()`, the
  metadata as attributes, and `raw`/`wire()` for the wire itself. Any other
  annotation that mentions `CaptureView` is refused rather than guessed at.
- **Returning.** A mapping is the output. `source.derive(body)` or
  `derived_capture(body, observed_at=... | derived_from=...)` builds the wire for
  a computed document (bytes verbatim, `str` as UTF-8, anything else as canonical
  JSON) for a `capture<K>` output field, including a `procedure_output` kind. Its
  observation time is the source's, or stated, and never the clock, so a re-run
  is byte-identical. `raise decline(code, ...)` refuses under a declared code; a
  returned `ProviderResult` passes through unchanged.
- **Testing.** `summarize.fn(...)` is the plain function, and
  `summarize.run(payload)` runs the operation over an input mapping exactly as
  the child harness does. The decorated object *is* the entrypoint
  (`module:summarize`): it declares `operations` and takes a
  `ProviderRunContext`, so the harness runs it with no special case.

**Packaging.** `discover_derives(module)` lists a module's derives sorted by
operation name. It refuses a module with none, an operation defined twice, and a
derive imported from another module. `build_single_file_package(module, *,
distribution, version, contracts, capture_kinds=(), built_against=(),
module_name=None, source_path=None, repository=None, revision=None,
backends=("local_env",))` builds the package's `registration.json` (schema 3,
`declares` trimmed to exactly what the operations reach out of the shapes given)
and `manifest.json` (one pure, endpoint-free, deterministic row per operation).
Every entrypoint is `<module_name>:<attribute>`, and the result is read back with
`load_registration` before it is returned. `load_single_file_module(path, *,
module_name=None)` imports a file by path under the packaged name and leaves no
import behind.

Core does not import this library, so a publisher in core drives the same thing
from an interpreter that has it installed:

```
python -m cruxible_provider_runtime.single_file describe FILE [--module-name NAME]
python -m cruxible_provider_runtime.single_file build FILE --distribution NAME \
    --version VERSION --declares DECLARES.json --out DIR [--module-name NAME] \
    [--source-path PATH] [--repository URL --revision SHA] [--backend KIND ...]
```

Each command prints one JSON document on stdout and exits 0. A failure prints
`{"error": {"kind", "message"}}` and exits 1, with `kind` one of
`import_failed`, `invalid_derive` or `invalid_package`. Anything the file prints
while it is imported goes to stderr. `build` writes `registration.json` and
`manifest.json` into `DIR` and reports the entry points, file digests,
operations and the runtime requirement. The distribution ships the module as
package `<module_name>/__init__.py` with both files beside it, and declares
exactly those entry points.

## Secret delivery in containers

Locally the executor is the child's parent, so it opens a descriptor over the
credential bundle and hands it across with `pass_fds`; the run context names the
number and `child` reads it. A container breaks that. A fresh container is given
stdin, stdout and stderr and nothing else, an executor has no way to pass a
descriptor across the boundary, and provider containers get no host mounts, so
a secret file cannot be bind-mounted into the image either. Something inside the
image has to turn a delivery the container runtime *can* perform into the
descriptor the child expects.

`cruxible_provider_runtime.container_entry` is that something, and it is the
images' `ENTRYPOINT`. The harness stays in `CMD`; the shim execs whatever argv it
is handed, so an image started with no secret flag runs exactly the process it
ran before the shim existed — and says nothing on the way, because stdout and
stderr are billed against one `output_bytes` budget and a byte the shim writes
is a byte the provider does not get.

```
python -m cruxible_provider_runtime.container_entry \
    [--secret-path <path> | --secret-pipe-fd <n>] \
    [--secret-pipe-timeout <seconds>] [--] <command> [args...]
```

### The two deliveries

| Flag | What the executor provides | What the shim does |
|---|---|---|
| `--secret-path <path>` | A file on a **tmpfs/ramfs** mount inside the container | Opens it (`O_NOFOLLOW`, `O_NONBLOCK`), refuses anything that is not a regular file on a memory-backed mount with exactly one name, refuses a bundle over the cap, **unlinks the path**, then reads it bounded into an anonymous in-memory copy |
| `--secret-pipe-fd <n>` | A one-shot pipe, written and left open on descriptor *n* | Drains it under the same bounded read and re-delivers the bytes the same way, so what the child reads has an end |

For path delivery, use mode `0600` for the same UID. A different UID can use
`0640` with a shared group. The shim refuses group writes and all world access.

Both end in the same thing: an anonymous descriptor carrying a copy of the
bundle, which is what the child inherits on the fixed number. Path mode copies
so a writer still holding the unlinked inode cannot change the child's
input. The child independently caps the bundle at 64 KiB and closes the
descriptor before importing any provider. It caps the run context on stdin at
64 MiB, allowing a 32 MiB Capture with its base64 transport and metadata.

Neither delivery leaves anything readable behind. The path is unlinked before
the exec, and the shim refuses rather than exec'ing unless the inode had exactly
one name before the unlink and none after — a second name is a bundle that
outlives the run, and asking the descriptor afterwards is the only question
whose answer is about the inode rather than the name. The pipe is spent.
Nothing about the material is on argv, in the environment, or on any listable
path by the time provider code starts.

Nothing the shim opens or reads can block indefinitely. The path is opened
`O_NONBLOCK`, so a FIFO planted where the bundle should be returns instead of
waiting for a writer, and every read runs against a deadline —
`SECRET_DRAIN_TIMEOUT_SECONDS`, five seconds, moved only by
`--secret-pipe-timeout <seconds>` and never by the environment. A run that hangs
is worse than one that refuses: it spends the wall clock of a run that never
started.

Before either delivery is arranged the shim closes every descriptor it holds
except the standard streams and the one it was named. That is not tidiness: a
pipe whose write end leaked into the container never reaches EOF. The sweep
reaches copies inside this process and nothing further, though — against a write
end the executor still holds outside the container, the deadline is the whole
defence.

### The fixed descriptor

The bundle always lands on **`container_entry.SECRET_CHANNEL_FD`** — descriptor
3, the first above the standard streams, and out of reach of the harness's own
`reserve_stdout()`, which duplicates stdout onto the lowest *free* number and so
lands on 4 with the bundle already open on 3.

The run context has to name the descriptor the child actually sees, and the
executor building that context is outside the image with no way to observe it.
So it calls the helper rather than writing an integer:

```python
from cruxible_provider_runtime import container_secret_channel

context = RunContext(..., secret_channel=container_secret_channel(sorted(bundle)))
```

`container_secret_channel(refs)` takes `SecretRef`s or bare ref strings and
returns a `SecretChannelSpec` on the fixed descriptor, refs sorted — the same
spec `execute.invoke` builds for the local path, for the same bundle.

### Refusals

The shim runs before there is a run context, a run id, or anywhere to put a
typed refusal, so it exits **78** with one line on stderr and no traceback —
a traceback from a process holding a bundle is one more place for bytes to end
up. The line is `shim_refused: <code>`, and the codes are closed:

| Code | Meaning |
|---|---|
| `secret_path_not_memory_backed` | The path's mount is not tmpfs or ramfs |
| `secret_path_unverifiable` | The filesystem type could not be read at all (see the platform note below) |
| `secret_path_unreadable` | Missing, a symlink, or not a regular file — a FIFO, directory, socket or device included |
| `secret_path_not_exclusive` | The bundle permissions were too broad, it had a second name before the unlink, or it still had one after it |
| `secret_bundle_too_large` | Over `MAX_SECRET_BUNDLE_BYTES` (64 KiB), the same rule `secrets` enforces, one process earlier |
| `secret_pipe_fd_invalid` | Not an open pipe, a standard stream, or a number no descriptor could have |
| `secret_pipe_timeout` | The delivery did not reach its end inside the deadline |
| `secret_delivery_failed` | The bundle could not be unlinked or re-delivered — and the code any unforeseen failure is rendered as, because no exception escapes as a traceback |
| `conflicting_secret_delivery`, `missing_option_value`, `invalid_option_value`, `no_command`, `exec_failed` | Malformed invocation |

Every one of these exits **78**, including the ones an executor reaches by
getting its own argv wrong. Exit 1 with a traceback is what a crashed child
looks like, and the executor has only the status and one line to tell the two
apart.

**Platform note.** The memory-backed check is `fstatfs` against the descriptor
the shim already holds — `f_type` compared to `TMPFS_MAGIC` / `RAMFS_MAGIC` —
which is a Linux interface CPython does not expose, so it is reached through
`ctypes`. Anywhere else, and on Linux if the call fails, the shim refuses
`secret_path_unverifiable` rather than guessing. `--secret-path` is therefore
**Linux-only**, which is where provider images run; `--secret-pipe-fd` is the
portable delivery.

### What the executor owes

1. **Use a private tmpfs file or a one-shot pipe.** For a file owned by
   the shim's effective user, use mode 0600. Group access is allowed only
   when the owner differs. The shim rejects all world permissions. The
   executor must exclude host bind mounts.
2. **Deliver on a mount private to this run, and writable by nothing else.**
   This is the obligation the shim cannot check for you. *Memory-backed is not
   private.* `fstatfs` answers "is this tmpfs or ramfs", and a `/dev/shm` shared
   through `--ipc=host` or a shared IPC namespace answers yes while another
   container reads the bundle out of it — demonstrated across two containers.
   `/dev` is devtmpfs, whose magic is tmpfs's, and it passes too. So the check
   is a **necessary condition, not a sufficient one**: it rejects overlayfs, a
   volume and the container's own non-tmpfs `/tmp`, and it cannot tell a mount
   that belongs to this run from one anybody can reach. Give the run its own
   tmpfs, mounted for this container alone, in a directory nothing else can
   write to — the second half matters because a writer in the delivery
   directory can plant a FIFO or a second name where the bundle should be, and
   the shim's answer to both is a refusal, not a run.
3. **Unlinking is the shim's job, not the executor's.** The executor must not
   delete the path itself; it has no way to know the shim has opened it, and a
   race there is a run that starts with no credentials.
4. **Write the descriptor number from `container_secret_channel`.** Never a
   literal in another repository.
5. **Close the pipe's write end.** The shim's descriptor sweep closes a copy
   that leaked into the container; the executor's own copy is outside the
   process and beyond its reach. An unclosed write end used to hang the run
   forever. It now refuses `secret_pipe_timeout` after
   `SECRET_DRAIN_TIMEOUT_SECONDS` — a bounded failure is not a working
   delivery, and the obligation stands.
6. **Keep the bundle under 64 KiB.** The same 64 KiB the executor's own channel
   writer enforces, the shim's `fstat` refuses past, and the shim's bounded
   drain stops at.


## What it does not own

Governance. The Provider build artifact, the Contracts an operation names, and
the Line that binds a slot to one exact `{build, operation}` live in core;
`registry.StubRegistry` exists so that this repository's conformance suite has
something to bind against, and
[`docs/core-integration-seam.md`](https://github.com/cruxible-ai/cruxible-providers/blob/main/docs/core-integration-seam.md)
specifies what replaces it.

## Honest boundaries

- The local isolated environment is **dependency isolation, not a security
  boundary**: a local provider runs with the operator's privileges. Containment
  of third-party providers comes only from the cloud container backend.
- Container builds are not claimed bit-reproducible. The image digest is
  authoritative, and its recorded provenance — provider artifact digest,
  materialization digest, base image digest, builder identity — must match the
  accepted artifact or the executor refuses it.
- Egress instrumentation proves **recording** (declared equals observed), not
  containment.
