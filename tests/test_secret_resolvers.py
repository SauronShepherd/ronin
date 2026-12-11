from __future__ import annotations

import os
from pathlib import Path

import pytest
from studio_core import SecretRef
from studio_storage import (
    CompositeSecretResolver,
    EnvironmentSecretResolver,
    MountedFileSecretResolver,
    SecretMaterial,
    SecretResolutionError,
)


def test_environment_secret_resolver_returns_redacted_material() -> None:
    resolver = EnvironmentSecretResolver({"RONIN_TEST_SECRET": "sensitive-value"})
    material = resolver.resolve(SecretRef("secret://env/RONIN_TEST_SECRET"))

    assert isinstance(material, SecretMaterial)
    assert material.reveal_text() == "sensitive-value"
    assert str(material) == "<redacted>"
    assert "sensitive-value" not in repr(material)


def test_environment_secret_resolver_fails_closed_for_missing_or_nested_names() -> None:
    resolver = EnvironmentSecretResolver({})
    with pytest.raises(SecretResolutionError, match="unavailable"):
        resolver.resolve(SecretRef("secret://env/MISSING"))
    with pytest.raises(SecretResolutionError, match="exactly one"):
        resolver.resolve(SecretRef("secret://env/group/name"))


def test_mounted_file_secret_resolver_reads_only_regular_files_under_root(tmp_path: Path) -> None:
    root = tmp_path / "secrets"
    root.mkdir()
    nested = root / "database"
    nested.mkdir()
    secret = nested / "password"
    secret.write_bytes(b"db-password")
    if os.name != "nt":
        secret.chmod(0o600)

    resolver = MountedFileSecretResolver(root)
    material = resolver.resolve(SecretRef("secret://file/database/password"))
    assert material.reveal_bytes() == b"db-password"


def test_mounted_file_secret_resolver_rejects_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "secrets"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside-secret")
    link = root / "link"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")

    resolver = MountedFileSecretResolver(root)
    with pytest.raises(SecretResolutionError, match="symbolic links"):
        resolver.resolve(SecretRef("secret://file/link"))


def test_secret_reference_percent_decoded_traversal_is_rejected(tmp_path: Path) -> None:
    resolver = MountedFileSecretResolver(tmp_path)
    with pytest.raises(SecretResolutionError, match="unsafe path"):
        resolver.resolve(SecretRef("secret://file/%2E%2E/outside"))


@pytest.mark.usefixtures("tmp_path")
def test_composite_resolver_dispatches_only_configured_backends() -> None:
    environment = EnvironmentSecretResolver({"API_TOKEN": "token-value"})
    composite = CompositeSecretResolver(environment=environment)
    assert composite.resolve(SecretRef("secret://env/API_TOKEN")).reveal_text() == "token-value"

    with pytest.raises(SecretResolutionError, match="not configured"):
        composite.resolve(SecretRef("secret://file/unavailable"))


def test_composite_resolver_supports_injected_external_backend_without_listing() -> None:
    class ExternalResolver:
        def resolve(self, reference: SecretRef) -> SecretMaterial:
            assert reference.uri == "secret://vault/app/token"
            return SecretMaterial(b"external-value")

    composite = CompositeSecretResolver(backends={"vault": ExternalResolver()})
    assert (
        composite.resolve(SecretRef("secret://vault/app/token")).reveal_text() == "external-value"
    )
    with pytest.raises(ValueError, match="reserved"):
        CompositeSecretResolver(backends={"env": ExternalResolver()})


def test_secret_material_rejects_empty_values() -> None:
    with pytest.raises(SecretResolutionError, match="empty"):
        SecretMaterial(b"")


def test_secret_material_rejects_non_bytes_values() -> None:
    with pytest.raises(SecretResolutionError, match="must be bytes"):
        SecretMaterial("plain-text")  # type: ignore[arg-type]


def test_secret_reference_rejects_invalid_percent_encoding(tmp_path: Path) -> None:
    resolver = MountedFileSecretResolver(tmp_path)
    with pytest.raises(SecretResolutionError, match="percent encoding"):
        resolver.resolve(SecretRef("secret://file/%ZZ"))


def test_secret_material_redacts_invalid_text_and_enforces_size() -> None:
    with pytest.raises(SecretResolutionError, match="valid text"):
        SecretMaterial(b"\xff").reveal_text()
    with pytest.raises(ValueError, match="must be positive"):
        MountedFileSecretResolver(Path(), max_secret_bytes=0)
