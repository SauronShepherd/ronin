"""Backend abstraction for Cloud Studio emulation providers.

Only this module knows how an external emulator is addressed. The topology,
editor and plugin API remain provider-neutral.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlencode, urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from .engine import CloudEmulator, CloudTopology, export_terraform, validate_workspace

DEFAULT_MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_MAX_ERROR_BYTES = 65_536
MAX_CONFIGURED_RESPONSE_BYTES = 100 * 1024 * 1024
MAX_COMMAND_OUTPUT_BYTES = 64 * 1024
MAX_TIMEOUT_SECONDS = 300.0
_SENSITIVE_FIELD = re.compile(
    r"(?:secret|token|password|credential|access[_-]?key|session[_-]?key)", re.IGNORECASE
)
_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:aws_secret_access_key|aws_access_key_id|aws_session_token|"
    r"localstack_auth_token|password|token|secret_key|access_key)\b\s*[:=]\s*)([^\s,;]+)"
)
_CLOUD_CREDENTIAL_ENVIRONMENT = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
    }
)


def _redact_text(value: str) -> str:
    """Remove configured credential values and common credential assignments."""

    for key, secret in sorted(os.environ.items(), key=lambda item: len(item[1]), reverse=True):
        if secret and len(secret) >= 4 and _SENSITIVE_FIELD.search(key):
            value = value.replace(secret, "[REDACTED]")
    return _SENSITIVE_ASSIGNMENT.sub(r"\1[REDACTED]", value)


def _redact_payload(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if _SENSITIVE_FIELD.search(str(key))
            else _redact_payload(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _validated_timeout(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
        or value > MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"{label} must be a finite number between 0 and {MAX_TIMEOUT_SECONDS} seconds"
        )
    return float(value)


def _tail_text(handle: object) -> str:
    handle = cast(object, handle)
    flush = getattr(handle, "flush", None)
    if callable(flush):
        flush()
    seek = getattr(handle, "seek")
    tell = getattr(handle, "tell")
    read = getattr(handle, "read")
    seek(0, os.SEEK_END)
    size = int(tell())
    seek(max(0, size - MAX_COMMAND_OUTPUT_BYTES))
    raw = read(MAX_COMMAND_OUTPUT_BYTES)
    if not isinstance(raw, bytes):
        raise ValueError("Terraform output stream returned non-bytes")
    prefix = b"[...output truncated...]\n" if size > MAX_COMMAND_OUTPUT_BYTES else b""
    return _redact_text((prefix + raw).decode("utf-8", errors="replace"))


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


class _ReadableResponse(Protocol):
    headers: object

    def read(self, amount: int = -1) -> bytes: ...


def _validated_endpoint(endpoint: str, *, allow_private_network: bool) -> SplitResult:
    try:
        parsed = urlsplit(endpoint)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise ValueError("emulator endpoint must use an absolute http or https URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError(
            "emulator endpoint must be an absolute http or https URL "
            "without credentials or fragment"
        )
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("emulator endpoint port must be between 1 and 65535")
    if not isinstance(allow_private_network, bool):
        raise ValueError("emulator allow_private_network must be boolean")
    if parsed.scheme == "http" and not allow_private_network:
        raise ValueError(
            "emulator HTTP endpoints must use HTTPS unless allow_private_network is enabled"
        )
    return parsed


def _resolved_addresses(
    hostname: str,
    port: int,
    *,
    allow_private_network: bool,
) -> tuple[str, ...]:
    try:
        addresses = tuple(
            sorted(
                {
                    ipaddress.ip_address(info[4][0]).compressed
                    for info in socket.getaddrinfo(
                        hostname,
                        port,
                        type=socket.SOCK_STREAM,
                    )
                }
            )
        )
    except (OSError, ValueError) as exc:
        raise OSError("emulator hostname could not be resolved safely") from exc
    if not addresses or (
        not allow_private_network
        and any(not ipaddress.ip_address(address).is_global for address in addresses)
    ):
        raise OSError("emulator hostname resolves to a non-public network")
    return addresses


def _open_without_redirects(
    request: Request,
    timeout: float,
    *,
    allow_private_network: bool,
) -> http.client.HTTPResponse:
    parsed = urlsplit(request.full_url)
    hostname = parsed.hostname
    if not hostname:
        raise OSError("emulator endpoint requires a hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = _resolved_addresses(
        hostname,
        port,
        allow_private_network=allow_private_network,
    )
    tls_context = ssl.create_default_context()

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            last_error: OSError | None = None
            for address in addresses:
                try:
                    self.sock = socket.create_connection((address, port), timeout=self.timeout)
                    return
                except OSError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
            raise OSError("emulator hostname has no connectable addresses")

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            last_error: OSError | None = None
            for address in addresses:
                try:
                    sock = socket.create_connection((address, port), timeout=self.timeout)
                    try:
                        self.sock = tls_context.wrap_socket(sock, server_hostname=self.host)
                    except OSError as exc:
                        sock.close()
                        raise exc
                    return
                except OSError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
            raise OSError("emulator hostname has no connectable addresses")

    class _PinnedHTTPHandler(HTTPHandler):
        def http_open(self, req: Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(HTTPSHandler):
        def https_open(self, req: Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTPSConnection, req)

    opener: OpenerDirector = build_opener(
        ProxyHandler({}),
        _RejectRedirects(),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    )
    return cast(http.client.HTTPResponse, opener.open(request, timeout=timeout))


def _validate_byte_limit(value: int, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > MAX_CONFIGURED_RESPONSE_BYTES
    ):
        raise ValueError(
            f"{label} must be an integer between 1 and {MAX_CONFIGURED_RESPONSE_BYTES}"
        )
    return value


def _read_bounded_response(
    response: _ReadableResponse,
    *,
    max_bytes: int,
    timeout_seconds: float,
) -> bytes:
    headers = getattr(response, "headers", {})
    get_header = getattr(headers, "get", None)
    content_length = get_header("Content-Length") if callable(get_header) else None
    if content_length is not None:
        try:
            declared_length = int(str(content_length).strip())
        except ValueError as exc:
            raise ValueError("HTTP backend response has an invalid Content-Length") from exc
        if declared_length < 0:
            raise ValueError("HTTP backend response has a negative Content-Length")
        if declared_length > max_bytes:
            raise ValueError("HTTP backend response exceeds configured byte limit")
    content_encoding = get_header("Content-Encoding") if callable(get_header) else None
    if content_encoding and str(content_encoding).casefold() not in {"identity"}:
        raise ValueError("HTTP backend response content-encoding is unsupported")

    deadline = time.monotonic() + timeout_seconds
    chunks: list[bytes] = []
    size = 0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("HTTP backend response exceeded timeout")
        chunk = response.read(min(64 * 1024, max_bytes - size + 1))
        if not isinstance(chunk, bytes):
            raise ValueError("HTTP backend response reader returned non-bytes")
        if not chunk:
            break
        size += len(chunk)
        if size > max_bytes:
            raise ValueError("HTTP backend response exceeds configured byte limit")
        chunks.append(chunk)
        if time.monotonic() >= deadline:
            raise TimeoutError("HTTP backend response exceeded timeout")
    return b"".join(chunks)


class EmulatorBackend(Protocol):
    name: str
    endpoint: str | None

    def apply(self, topology: CloudTopology) -> dict[str, object]: ...

    def health(self) -> dict[str, object]: ...

    def plan(self, topology: CloudTopology) -> dict[str, object]: ...

    def validate(self) -> dict[str, object]: ...

    def refresh(self) -> dict[str, object]: ...

    def destroy(self) -> dict[str, object]: ...

    def state_list(self) -> dict[str, object]: ...


@dataclass
class InMemoryBackend:
    emulator: CloudEmulator
    name: str = "in-memory"
    endpoint: str | None = None

    def apply(self, topology: CloudTopology) -> dict[str, object]:
        return self.emulator.apply(topology)

    def health(self) -> dict[str, object]:
        return {"backend": self.name, "available": True, "endpoint": self.endpoint}

    def plan(self, topology: CloudTopology) -> dict[str, object]:
        return self.emulator.plan(topology)

    def validate(self) -> dict[str, object]:
        return {"returncode": 0, "stdout": "in-memory topology valid", "stderr": ""}

    def refresh(self) -> dict[str, object]:
        return self.emulator.refresh()

    def destroy(self) -> dict[str, object]:
        return self.emulator.destroy()

    def state_list(self) -> dict[str, object]:
        return {"returncode": 0, "stdout": ""}


class HttpBackendError(RuntimeError):
    """Structured RFC 9457-compatible failure returned by an HTTP backend."""

    def __init__(self, status_code: int, problem: dict[str, object]) -> None:
        self.status_code = status_code
        self.problem = problem
        title = problem.get("title", "HTTP backend request failed")
        detail = problem.get("detail", "")
        super().__init__(f"{status_code} {title}: {detail}".rstrip())


@dataclass
class HttpEmulatorBackend:
    """JSON HTTP client for a Cloud Studio-compatible external backend."""

    name: str
    endpoint: str | None
    license_required: bool = False
    timeout_seconds: float = 2.0
    allow_private_network: bool = False
    workspace_id: str = "default"
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_error_bytes: int = DEFAULT_MAX_ERROR_BYTES

    def __post_init__(self) -> None:
        self.timeout_seconds = _validated_timeout(self.timeout_seconds, "HTTP timeout_seconds")
        validate_workspace(self.workspace_id)
        _validate_byte_limit(self.max_response_bytes, "HTTP max_response_bytes")
        _validate_byte_limit(self.max_error_bytes, "HTTP max_error_bytes")

    def _request(
        self,
        method: str,
        operation: str,
        payload: dict[str, object] | None = None,
    ) -> dict[str, object]:
        if self.endpoint is None:
            raise ValueError("emulator endpoint is not configured")
        _validated_endpoint(
            self.endpoint,
            allow_private_network=self.allow_private_network,
        )
        if not isinstance(self.workspace_id, str) or not self.workspace_id.strip():
            raise ValueError("Cloud Studio backend workspace_id must be non-empty")
        url = (
            self.endpoint.rstrip("/")
            + "/v1/cloud-studio/"
            + operation
            + "?"
            + urlencode({"workspace_id": self.workspace_id})
        )
        data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
        request = Request(  # noqa: S310 - endpoint was validated above
            url,
            data=data,
            method=method,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with _open_without_redirects(
                request,
                timeout=self.timeout_seconds,
                allow_private_network=self.allow_private_network,
            ) as response:
                body = _read_bounded_response(
                    cast(_ReadableResponse, response),
                    max_bytes=self.max_response_bytes,
                    timeout_seconds=self.timeout_seconds,
                ).decode("utf-8")
                result = json.loads(body) if body else {}
                if not isinstance(result, dict):
                    raise ValueError("HTTP backend response must be a JSON object")
                return cast(dict[str, object], _redact_payload(result))
        except HTTPError as exc:
            try:
                body = _read_bounded_response(
                    cast(_ReadableResponse, exc),
                    max_bytes=self.max_error_bytes,
                    timeout_seconds=self.timeout_seconds,
                ).decode("utf-8")
                problem = json.loads(body) if body else {}
            except (TimeoutError, ValueError, UnicodeDecodeError) as error:
                problem = {
                    "title": "HTTP backend error response rejected",
                    "detail": str(error),
                }
            finally:
                exc.close()
            if not isinstance(problem, dict):
                problem = {}
            problem = cast(dict[str, object], _redact_payload(problem))
            problem.setdefault("status", exc.code)
            problem.setdefault("title", "HTTP backend request failed")
            raise HttpBackendError(exc.code, problem) from exc
        except (OSError, URLError, TimeoutError) as exc:
            raise TimeoutError(f"HTTP backend request failed: {url}: {exc}") from exc

    def apply(self, topology: CloudTopology) -> dict[str, object]:
        errors = topology.validate()
        if errors:
            raise ValueError("invalid topology: " + "; ".join(errors))
        resources = [
            {"id": r.id, "type": r.type, "name": r.name, "properties": r.properties}
            for r in topology.resources
        ]
        return self._request(
            "POST", "apply", {"resources": resources, "edges": list(topology.edges)}
        )

    def plan(self, topology: CloudTopology) -> dict[str, object]:
        errors = topology.validate()
        if errors:
            raise ValueError("invalid topology: " + "; ".join(errors))
        resources = [
            {"id": r.id, "type": r.type, "name": r.name, "properties": r.properties}
            for r in topology.resources
        ]
        return self._request(
            "POST", "plan", {"resources": resources, "edges": list(topology.edges)}
        )

    def validate(self) -> dict[str, object]:
        return {"status": "valid", "backend": self.name}

    def refresh(self) -> dict[str, object]:
        return self._request("GET", "refresh")

    def destroy(self) -> dict[str, object]:
        return self._request("POST", "destroy", {})

    def state_list(self) -> dict[str, object]:
        return {"status": "unsupported", "backend": self.name}

    def health(self) -> dict[str, object]:
        result: dict[str, object] = {
            "backend": self.name,
            "available": False,
            "endpoint": self.endpoint,
            "license_required": self.license_required,
        }
        try:
            if self.endpoint is None:
                raise ValueError("emulator endpoint is not configured")
            _validated_endpoint(
                self.endpoint,
                allow_private_network=self.allow_private_network,
            )
            request = Request(self.endpoint, method="GET")  # noqa: S310
            with _open_without_redirects(
                request,
                timeout=self.timeout_seconds,
                allow_private_network=self.allow_private_network,
            ) as response:
                result["available"] = 200 <= response.status < 300
                result["status_code"] = response.status
        except HTTPError as exc:
            exc.close()
            result["available"] = False
            result["status_code"] = exc.code
        except (OSError, URLError, TimeoutError, ValueError) as exc:
            result["error"] = str(exc)
        return result


@dataclass
class TerraformEmulatorBackend(HttpEmulatorBackend):
    """Execute Terraform against an AWS-wire-compatible local emulator."""

    workspace_dir: str = ".ronin/cloud-studio/terraform"
    terraform_executable: str = "terraform"
    command_timeout_seconds: float = 120.0
    plugin_cache_dir: str | None = None
    initialized: bool = False
    _operation_lock: RLock = field(default_factory=RLock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.command_timeout_seconds = _validated_timeout(
            self.command_timeout_seconds, "Terraform command_timeout_seconds"
        )

    def _run(self, *arguments: str) -> dict[str, object]:
        if self.endpoint is not None:
            _validated_endpoint(
                self.endpoint,
                allow_private_network=self.allow_private_network,
            )
        environment = os.environ.copy()
        for key in _CLOUD_CREDENTIAL_ENVIRONMENT:
            environment.pop(key, None)
        if self.plugin_cache_dir:
            Path(self.plugin_cache_dir).mkdir(parents=True, exist_ok=True)
            environment["TF_PLUGIN_CACHE_DIR"] = self.plugin_cache_dir
        command_arguments = list(arguments)
        if (
            self.endpoint is not None
            and arguments
            and arguments[0]
            in {
                "plan",
                "apply",
                "refresh",
                "destroy",
            }
        ):
            command_arguments.extend(("-var", f"endpoint={self.endpoint}"))
        command = [self.terraform_executable, f"-chdir={self.workspace_dir}", *command_arguments]
        with (
            tempfile.TemporaryFile(mode="w+b") as stdout,
            tempfile.TemporaryFile(mode="w+b") as stderr,
        ):
            process_kwargs: dict[str, object] = {
                "stdin": subprocess.DEVNULL,
                "stdout": stdout,
                "stderr": stderr,
                "env": environment,
            }
            if os.name == "nt":
                process_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                process_kwargs["start_new_session"] = True
            try:
                process = subprocess.Popen(  # noqa: S603 - configured local Terraform binary
                    command,
                    **process_kwargs,
                )
                returncode = process.wait(timeout=self.command_timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise TimeoutError(
                    f"Terraform command timed out after {self.command_timeout_seconds}s: "
                    f"{arguments}"
                ) from exc
            except OSError as exc:
                raise RuntimeError(
                    f"Terraform command could not start: {_redact_text(str(exc))}"
                ) from exc
            result: dict[str, object] = {
                "command": list(arguments),
                "returncode": returncode,
                "stdout": _tail_text(stdout),
                "stderr": _tail_text(stderr),
            }
        if returncode:
            raise RuntimeError(json.dumps(_redact_payload(result)))
        return result

    def _write_config(self, topology: CloudTopology) -> None:
        errors = topology.validate()
        if errors:
            raise ValueError("invalid topology: " + "; ".join(errors))
        root = Path(self.workspace_dir)
        root.mkdir(parents=True, exist_ok=True)
        (root / "main.tf").write_text(
            "terraform {\n"
            '  required_version = "= 1.13.5"\n'
            "  required_providers {\n"
            "    aws = {\n"
            '      source  = "hashicorp/aws"\n'
            '      version = "= 6.65.0"\n'
            "    }\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        (root / "provider.tf").write_text(terraform_provider_config(self), encoding="utf-8")
        (root / "variables.tf").write_text(
            'variable "region" {\n  type = string\n  default = "us-east-1"\n}\n\n'
            'variable "endpoint" {\n  type = string\n  default = "http://127.0.0.1:4566"\n}\n',
            encoding="utf-8",
        )
        (root / "resources.tf").write_text(export_terraform(topology), encoding="utf-8")
        lock_template = Path(__file__).with_name("terraform.lock.hcl")
        (root / ".terraform.lock.hcl").write_text(
            lock_template.read_text(encoding="utf-8"), encoding="utf-8"
        )

    def _ensure_initialized(self) -> None:
        if not self.initialized:
            self._run("init", "-backend=false", "-input=false", "-lockfile=readonly")
            self.initialized = True

    def plan(self, topology: CloudTopology) -> dict[str, object]:
        with self._operation_lock:
            self._write_config(topology)
            self._ensure_initialized()
            return self._run("plan", "-input=false", "-no-color")

    def validate(self) -> dict[str, object]:
        with self._operation_lock:
            self._ensure_initialized()
            return self._run("validate", "-no-color")

    def apply(self, topology: CloudTopology) -> dict[str, object]:
        with self._operation_lock:
            self._write_config(topology)
            self._ensure_initialized()
            return self._run("apply", "-auto-approve", "-input=false", "-no-color")

    def refresh(self) -> dict[str, object]:
        with self._operation_lock:
            self._ensure_initialized()
            return self._run("refresh", "-input=false", "-no-color")

    def destroy(self) -> dict[str, object]:
        with self._operation_lock:
            self._ensure_initialized()
            return self._run("destroy", "-auto-approve", "-input=false", "-no-color")

    def state_list(self) -> dict[str, object]:
        with self._operation_lock:
            self._ensure_initialized()
            return self._run("state", "list", "-no-color")


def terraform_provider_config(
    backend: EmulatorBackend, services: tuple[str, ...] = ("s3", "lambda", "sqs", "dynamodb")
) -> str:
    """Render endpoint overrides compatible with the AWS Terraform provider."""
    if backend.endpoint is None:
        return 'provider "aws" { region = "us-east-1" }\n'
    endpoints = "\n".join(f"    {service} = var.endpoint" for service in services)
    return (
        'provider "aws" {\n'
        "  region                      = var.region\n"
        '  access_key                  = "cloud-studio"\n'
        '  secret_key                  = "cloud-studio"\n'
        "  skip_credentials_validation = true\n"
        "  skip_metadata_api_check     = true\n"
        "  skip_requesting_account_id  = true\n"
        "  s3_use_path_style           = true\n"
        "  endpoints {\n" + endpoints + "\n  }\n}\n"
    )


def create_backend(
    kind: str = "in-memory",
    endpoint: str | None = None,
    workspace_dir: str | None = None,
    iac_executable: str = "terraform",
    allow_private_network: bool = False,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_error_bytes: int = DEFAULT_MAX_ERROR_BYTES,
) -> EmulatorBackend:
    if kind == "in-memory":
        return InMemoryBackend(CloudEmulator())
    if kind == "floci":
        configured_endpoint = endpoint or "http://127.0.0.1:4566"
        return TerraformEmulatorBackend(
            "floci",
            configured_endpoint,
            workspace_dir=workspace_dir or ".ronin/cloud-studio/terraform/floci",
            plugin_cache_dir=os.getenv("TF_PLUGIN_CACHE_DIR") or None,
            terraform_executable=iac_executable,
            allow_private_network=allow_private_network or endpoint is None,
            max_response_bytes=max_response_bytes,
            max_error_bytes=max_error_bytes,
        )
    if kind == "localstack":
        configured_endpoint = endpoint or "http://127.0.0.1:4566"
        return TerraformEmulatorBackend(
            "localstack",
            configured_endpoint,
            license_required=True,
            workspace_dir=workspace_dir or ".ronin/cloud-studio/terraform/localstack",
            plugin_cache_dir=os.getenv("TF_PLUGIN_CACHE_DIR") or None,
            terraform_executable=iac_executable,
            allow_private_network=allow_private_network or endpoint is None,
            max_response_bytes=max_response_bytes,
            max_error_bytes=max_error_bytes,
        )
    raise ValueError(f"unsupported emulator backend: {kind}")
