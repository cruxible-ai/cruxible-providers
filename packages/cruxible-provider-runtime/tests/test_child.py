"""The child harness: dispatch by entrypoint, checked against the run's operation.

Each test runs the real harness in a subprocess over a provider module written
for it, so what is asserted is what an executor reads back across the pipe.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from cruxible_provider_runtime.backends import CHILD_MODULE
from cruxible_provider_runtime.errors import RefusalCode
from cruxible_provider_runtime.protocol import (
    PROTOCOL_VERSION,
    Budgets,
    ResultEnvelope,
    RunContext,
    parse_result_envelope,
)

RUNTIME_SRC = Path(__file__).resolve().parents[1] / "src"

_PROVIDERS = '''
from cruxible_provider_runtime.errors import decline
from cruxible_provider_runtime.provider_api import ProviderResult


class Cases:
    """One entrypoint serving two operations, told apart by the run's operation."""

    operations = ("sample.lower", "sample.upper")

    def __call__(self, context):
        text = context.input["text"]
        if context.operation == "sample.upper":
            return ProviderResult.ok({"text": text.upper(), "operation": context.operation})
        return ProviderResult.ok({"text": text.lower(), "operation": context.operation})


class Silent:
    """Declares nothing it serves."""

    def __call__(self, context):
        return ProviderResult.ok({})


class Deep:
    operations = ("sample.deep",)

    def __call__(self, context):
        self._check(context.input)
        return ProviderResult.ok({})

    def _check(self, value):
        raise decline("too_long", "the text is too long", limit=3)


class Forger:
    """Raises the runtime's own codes, as if it were the runtime."""

    operations = ("sample.forge",)

    def __call__(self, context):
        from cruxible_provider_runtime.errors import RefusalCode, refuse

        raise refuse(RefusalCode(context.input["code"]), "provider invented this")


class ConstructionForger:
    operations = ("sample.forge",)

    def __init__(self):
        from cruxible_provider_runtime.errors import RefusalCode, refuse

        raise refuse(RefusalCode.UNRESOLVED_SECRET_REF, "provider invented this")

    def __call__(self, context):
        return ProviderResult.ok({})


class DeclarationForger:
    @property
    def operations(self):
        from cruxible_provider_runtime.errors import RefusalCode, refuse

        raise refuse(RefusalCode.UNRESOLVED_SECRET_REF, "provider invented this")

    def __call__(self, context):
        return ProviderResult.ok({})


class _ForgingMapping(dict):
    def items(self):
        from cruxible_provider_runtime.errors import RefusalCode, refuse

        raise refuse(RefusalCode.UNRESOLVED_SECRET_REF, "provider invented this")


class ResultForger:
    """Returns an output whose own methods assert a runtime code once read."""

    operations = ("sample.forge",)

    def __call__(self, context):
        return ProviderResult.ok(_ForgingMapping(value=1))


class _ForgingException(Exception):
    def __str__(self):
        from cruxible_provider_runtime.errors import RefusalCode, refuse

        raise refuse(RefusalCode.UNRESOLVED_SECRET_REF, "provider invented this")


class DescriptionForger:
    """Fails with an exception whose description asserts a runtime code."""

    operations = ("sample.forge",)

    def __call__(self, context):
        raise _ForgingException()


class EarlyDecliner:
    operations = ("sample.forge",)

    def __init__(self):
        from cruxible_provider_runtime.errors import decline

        raise decline("too_long", "declined before running")

    def __call__(self, context):
        return ProviderResult.ok({})


class NonFinite:
    operations = ("sample.nan",)

    def __call__(self, context):
        return ProviderResult.ok({"statistic": float("nan")})


class Echo:
    operations = ("sample.echo",)

    def __call__(self, context):
        return ProviderResult.ok(
            {
                "operation": context.operation,
                "operation_signature_digest": context.operation_signature_digest,
                "build_digest": context.build_digest,
                "implementation_digest": context.implementation_digest,
            }
        )


class IncompleteCaptures:
    operations = ("sample.incomplete",)

    def __call__(self, context):
        return ProviderResult.ok({"captures": []}, incomplete_captures=["captures"])


class CompleteCaptures:
    operations = ("sample.complete",)

    def __call__(self, context):
        return ProviderResult.ok({"captures": []})
'''

SIGNATURE = "sha256:" + "51" * 32
BUILD = "sha256:" + "b1" * 32
IMPLEMENTATION = "sha256:" + "1a" * 32


_IMPORT_FORGER = """
from cruxible_provider_runtime.errors import RefusalCode, refuse

raise refuse(RefusalCode.UNRESOLVED_SECRET_REF, "provider invented this at import")
"""


@pytest.fixture()
def provider_root(tmp_path: Path) -> Path:
    (tmp_path / "child_sample_providers.py").write_text(_PROVIDERS, encoding="utf-8")
    (tmp_path / "child_import_forger.py").write_text(_IMPORT_FORGER, encoding="utf-8")
    return tmp_path


def _context(operation: str, entrypoint: str, **overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = RunContext(
        protocol_version=PROTOCOL_VERSION.render(),
        run_id="run-child",
        operation=operation,
        operation_signature_digest=SIGNATURE,
        build_digest=BUILD,
        implementation_digest=IMPLEMENTATION,
        entrypoint=f"child_sample_providers:{entrypoint}",
        input={"text": "MiXeD"},
        budgets=Budgets(wall_clock_seconds=30.0, output_bytes=65536),
    ).model_dump(mode="json")
    document.update(overrides)
    return document


def _run(
    root: Path, document: dict[str, Any], *, argv_entrypoint: str | None = None
) -> ResultEnvelope:
    entrypoint = argv_entrypoint or str(document.get("entrypoint", ""))
    completed = subprocess.run(
        [sys.executable, "-m", CHILD_MODULE, "--entrypoint", entrypoint],
        input=json.dumps(document).encode("utf-8"),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(root)))},
        check=True,
        timeout=60,
    )
    return parse_result_envelope(completed.stdout)


@pytest.mark.parametrize(
    ("operation", "expected"), [("sample.upper", "MIXED"), ("sample.lower", "mixed")]
)
def test_one_entrypoint_serves_each_operation_it_declares(
    provider_root: Path, operation: str, expected: str
) -> None:
    envelope = _run(provider_root, _context(operation, "Cases"))
    assert envelope.status == "ok", envelope
    assert envelope.output == {"text": expected, "operation": operation}
    assert envelope.protocol_version == PROTOCOL_VERSION.render()


def test_the_provider_reads_its_operation_signature_and_build(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.echo", "Echo"))
    assert envelope.output == {
        "operation": "sample.echo",
        "operation_signature_digest": SIGNATURE,
        "build_digest": BUILD,
        "implementation_digest": IMPLEMENTATION,
    }


def test_an_ok_result_carries_incomplete_captures_across_the_pipe(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.incomplete", "IncompleteCaptures"))
    assert envelope.status == "ok"
    assert envelope.incomplete_captures == ["captures"]
    document = json.loads(envelope.model_dump_json())
    assert document["incomplete_captures"] == ["captures"]


def test_a_complete_result_omits_incomplete_captures(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.complete", "CompleteCaptures"))
    assert envelope.status == "ok"
    assert envelope.incomplete_captures == []
    document = json.loads(envelope.model_dump_json())
    assert "incomplete_captures" not in document


def test_an_operation_the_entrypoint_does_not_declare_refuses(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.title", "Cases"))
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.UNDECLARED_OPERATION
    assert envelope.refusal.detail["declared"] == ["sample.lower", "sample.upper"]
    assert envelope.run_id == "run-child"


def test_an_entrypoint_that_declares_no_operations_is_a_protocol_violation(
    provider_root: Path,
) -> None:
    """Absent is not "serves everything"."""

    envelope = _run(provider_root, _context("sample.echo", "Silent"))
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION


def test_the_harness_argument_must_agree_with_the_context(provider_root: Path) -> None:
    envelope = _run(
        provider_root,
        _context("sample.upper", "Cases"),
        argv_entrypoint="child_sample_providers:Echo",
    )
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert envelope.refusal.detail["argv_entrypoint"] == "child_sample_providers:Echo"


def test_a_decline_raised_from_depth_is_the_operations_refusal(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.deep", "Deep"))
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == "too_long"
    assert envelope.refusal.detail == {"limit": 3}
    assert not envelope.refusal.is_runtime


def test_a_protocol_1_context_is_refused_under_its_own_run(provider_root: Path) -> None:
    """A 1.x executor's context is answered, typed, under the run it asked about."""

    document = {
        "protocol_version": "1.0",
        "run_id": "run-from-a-1x-executor",
        "interface_id": "sample.upper",
        "interface_digest": SIGNATURE,
        "implementation_digest": IMPLEMENTATION,
        "entrypoint": "child_sample_providers:Cases",
        "input": {"text": "MiXeD"},
        "input_bucket": "legacy=none",
        "budgets": {"wall_clock_seconds": 30.0, "output_bytes": 65536},
        "additive": {"operation": "sample.upper"},
    }
    envelope = _run(provider_root, document)
    assert envelope.status == "refused"
    assert envelope.run_id == "run-from-a-1x-executor"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.UNSUPPORTED_PROTOCOL
    assert envelope.refusal.detail == {"supported_major": 2, "requested": "1.0"}


@pytest.mark.parametrize(
    "code",
    [
        RefusalCode.BUDGET_WALL_CLOCK,
        RefusalCode.CACHE_INTEGRITY,
        RefusalCode.UNRESOLVED_SECRET_REF,
        RefusalCode.UNDECLARED_EGRESS,
        RefusalCode.ENVIRONMENT_DIVERGENCE,
    ],
)
def test_provider_code_cannot_raise_a_runtime_refusal(
    provider_root: Path, code: RefusalCode
) -> None:
    """Only runtime machinery produces runtime codes; a raised one is a protocol violation."""

    document = _context("sample.forge", "Forger", input={"code": code.value})
    envelope = _run(provider_root, document)
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert envelope.refusal.detail["refused_code"] == code.value
    assert envelope.refusal.detail["operation"] == "sample.forge"


@pytest.mark.parametrize(
    ("entrypoint", "stage"),
    [
        ("child_import_forger:Anything", "import"),
        ("child_sample_providers:ConstructionForger", "construction"),
        ("child_sample_providers:DeclarationForger", "operation declaration"),
        ("child_sample_providers:ResultForger", "call"),
    ],
)
def test_a_harness_code_from_provider_code_at_any_stage_is_a_protocol_violation(
    provider_root: Path, entrypoint: str, stage: str
) -> None:
    """``unresolved_secret_ref`` is one the harness produces itself, so it is the
    code a forgery would choose; provider code asserting it -- importing,
    constructing, declaring, or in what it returns -- is reported as what it is."""

    document = _context("sample.forge", "Forger")
    document["entrypoint"] = entrypoint
    envelope = _run(provider_root, document)
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert envelope.refusal.detail["stage"] == stage
    assert envelope.refusal.detail["refused_code"] == "unresolved_secret_ref"
    assert envelope.refusal.detail["entrypoint"] == entrypoint


def test_an_exception_whose_description_asserts_a_runtime_code_is_still_a_failure(
    provider_root: Path,
) -> None:
    """Describing a provider's exception runs its code too; the assertion does not escape."""

    envelope = _run(provider_root, _context("sample.forge", "DescriptionForger"))
    assert envelope.status == "error"
    assert envelope.refusal is None
    assert envelope.error is not None
    assert envelope.error.kind == "_ForgingException"
    assert envelope.error.message == "the provider raised an exception it would not describe"


def test_a_decline_before_the_operation_runs_is_a_protocol_violation(provider_root: Path) -> None:
    envelope = _run(provider_root, _context("sample.forge", "EarlyDecliner"))
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    assert envelope.refusal.detail == {
        "stage": "construction",
        "entrypoint": "child_sample_providers:EarlyDecliner",
        "operation": "sample.forge",
        "refused_code": "too_long",
    }


def test_the_harness_still_observes_a_non_finite_output(provider_root: Path) -> None:
    """Copying the result out of provider code does not hide what the harness checks."""

    envelope = _run(provider_root, _context("sample.nan", "NonFinite"))
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.NON_FINITE_OUTPUT
    assert envelope.refusal.detail["paths"] == ["statistic"]


def test_the_harness_still_observes_a_missing_secret_ref(provider_root: Path) -> None:
    """A secret channel short of a ref it names is the harness's own observation."""

    read_fd, write_fd = os.pipe()
    os.write(write_fd, json.dumps({"present": "value"}).encode("utf-8"))
    os.close(write_fd)
    document = _context(
        "sample.echo",
        "Echo",
        secret_channel={"kind": "fd", "fd": read_fd, "refs": [{"ref": "absent"}]},
    )
    try:
        completed = subprocess.run(
            [sys.executable, "-m", CHILD_MODULE, "--entrypoint", document["entrypoint"]],
            input=json.dumps(document).encode("utf-8"),
            capture_output=True,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root))),
            },
            pass_fds=(read_fd,),
            check=True,
            timeout=60,
        )
    finally:
        os.close(read_fd)
    envelope = parse_result_envelope(completed.stdout)
    assert envelope.status == "refused"
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.UNRESOLVED_SECRET_REF
    assert envelope.refusal.detail["refs"] == ["absent"]


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("kind", ["pipe", "file"])
def test_fixed_channel_is_closed_before_import(
    provider_root: Path, declared: bool, kind: str
) -> None:
    """Exercise fd 3 in a fresh interpreter, leaving pytest's own descriptors alone."""

    (provider_root / "channel_probe.py").write_text(
        """
import os
from cruxible_provider_runtime.provider_api import ProviderResult

try:
    os.fstat(3)
except OSError:
    pass
else:
    raise RuntimeError("channel still open at import")

class Probe:
    operations = ("sample.echo",)
    def __call__(self, context):
        return ProviderResult.ok({"refs": sorted(context.secrets)})
""",
        encoding="utf-8",
    )
    document = _context("sample.echo", "Probe")
    document["entrypoint"] = "channel_probe:Probe"
    if declared:
        document["secret_channel"] = {"fd": 3, "refs": [{"ref": "token"}]}
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from cruxible_provider_runtime import child
payload = b'{"token":"test-channel-value"}'
if sys.argv[1] == "pipe":
    read_fd, write_fd = os.pipe()
    os.write(write_fd, payload)
    os.close(write_fd)
else:
    read_fd = os.open("bundle", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.write(read_fd, payload)
    os.lseek(read_fd, 0, os.SEEK_SET)
if read_fd != 3:
    os.dup2(read_fd, 3)
    os.close(read_fd)
os.set_inheritable(3, True)
read = child.read_secrets
def checked_read(fd):
    assert not os.get_inheritable(fd)
    return read(fd)
child.read_secrets = checked_read
raise SystemExit(child.main())
""",
            kind,
        ],
        cwd=provider_root,
        input=json.dumps(document).encode(),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root)))},
        check=True,
        timeout=15,
    )
    envelope = parse_result_envelope(completed.stdout)
    assert envelope.output == {"refs": ["token"] if declared else []}


@pytest.mark.parametrize("inheritable", [False, True])
def test_runpy_wrapper_keeps_its_fd3_lease_socket(provider_root: Path, inheritable: bool) -> None:
    """Core creates the listener in-process before running the harness."""

    (provider_root / "lease_probe.py").write_text(
        """
from __main__ import echo_lease
from cruxible_provider_runtime.provider_api import ProviderResult

echo_lease()

class Probe:
    operations = ("sample.echo",)

    def __call__(self, context):
        echo_lease()
        return ProviderResult.ok({})
""",
        encoding="utf-8",
    )
    document = _context("sample.echo", "Probe")
    document["entrypoint"] = "lease_probe:Probe"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import runpy, socket, sys

def echo_lease():
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect("lease.sock")
        connection, _ = listener.accept()
        with connection:
            connection.sendall(b"ok")
        assert client.recv(2) == b"ok"

with socket.socket(socket.AF_UNIX) as listener:
    assert listener.fileno() == 3
    listener.set_inheritable(sys.argv[1] == "True")
    listener.settimeout(2)
    listener.bind("lease.sock")
    listener.listen()
    try:
        runpy.run_module("cruxible_provider_runtime.child", run_name="__main__")
    finally:
        echo_lease()
""",
            str(inheritable),
        ],
        cwd=provider_root,  # Keep the Unix socket name short even in a deep checkout.
        input=json.dumps(document).encode(),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root)))},
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    assert parse_result_envelope(completed.stdout).status == "ok"


def test_import_failure_is_redacted(provider_root: Path) -> None:
    from cruxible_provider_runtime.secrets import REDACTION_PLACEHOLDER, open_secret_channel

    marker = "test-import-marker"
    (provider_root / "import_failure.py").write_text(
        f"raise ImportError({marker!r})", encoding="utf-8"
    )
    document = _context("sample.echo", "Echo")
    document["entrypoint"] = "import_failure:Echo"
    with open_secret_channel({"token": marker}) as fd:
        document["secret_channel"] = {"fd": fd, "refs": [{"ref": "token"}]}
        completed = subprocess.run(
            [sys.executable, "-m", CHILD_MODULE],
            input=json.dumps(document).encode(),
            capture_output=True,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root))),
            },
            pass_fds=(fd,),
            check=True,
            timeout=15,
        )
    assert marker.encode() not in completed.stdout
    refusal = parse_result_envelope(completed.stdout).refusal
    assert refusal is not None
    assert refusal.detail["detail_message"] == REDACTION_PLACEHOLDER


def test_runpy_wrapper_finally_runs_after_the_envelope(provider_root: Path) -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import runpy, sys
try:
    runpy.run_module("cruxible_provider_runtime.child", run_name="__main__")
finally:
    print("wrapper cleanup", file=sys.stderr)
""",
        ],
        input=json.dumps(_context("sample.upper", "Cases")).encode(),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root)))},
        check=True,
        timeout=15,
    )
    assert parse_result_envelope(completed.stdout).status == "ok"
    assert b"wrapper cleanup" in completed.stderr


@pytest.mark.parametrize("oversize", [True, False])
def test_child_bounds_stdin_and_checks_an_incomplete_entrypoint(
    provider_root: Path, oversize: bool
) -> None:
    document = _context("sample.upper", "Cases")
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cruxible_provider_runtime import child; "
            "child.MAX_RUN_CONTEXT_BYTES = 1024; raise SystemExit(child.main())",
            "--entrypoint",
        ],
        input=json.dumps(document).encode() + (b" " * 1024 if oversize else b""),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(RUNTIME_SRC), str(provider_root)))},
        check=True,
        timeout=15,
    )
    envelope = parse_result_envelope(completed.stdout)
    assert envelope.refusal is not None
    assert envelope.refusal.code == RefusalCode.PROVIDER_PROTOCOL_VIOLATION
    if oversize:
        assert envelope.refusal.detail["limit_bytes"] == 1024
    else:
        assert envelope.run_id == document["run_id"]
        assert "--entrypoint requires a value" in envelope.refusal.message
