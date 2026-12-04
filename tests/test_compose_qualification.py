from pathlib import Path

import pytest

from tools.compose_qualification import ComposeQualificationError, qualify_compose


def test_repository_compose_appliance_contract_is_qualified():
    assert qualify_compose(Path("compose.yaml"))


def test_public_compose_does_not_publish_model_provider_services():
    compose = Path("compose.yaml").read_text(encoding="utf-8").casefold()
    forbidden = ("ollama", "llama.cpp", "vllm", "ai-ollama", "ai-llama-cpp", "ai-vllm")
    assert not [name for name in forbidden if name in compose]


def test_compose_qualification_rejects_public_postgres_port(tmp_path):
    compose = (
        Path("compose.yaml")
        .read_text(encoding="utf-8")
        .replace("127.0.0.1:${RONIN_POSTGRES_PORT:-5432}:5432", "${RONIN_POSTGRES_PORT:-5432}:5432")
    )
    path = tmp_path / "compose.yaml"
    path.write_text(compose, encoding="utf-8")
    with pytest.raises(ComposeQualificationError, match="loopback"):
        qualify_compose(path)


def test_compose_qualification_rejects_mutable_postgres_image(tmp_path):
    compose = Path("compose.yaml").read_text(encoding="utf-8")
    path = tmp_path / "compose.yaml"
    path.write_text(
        compose.replace(
            "postgres:16.4-alpine@sha256:"
            "5660c2cbfea50c7a9127d17dc4e48543eedd3d7a41a595a2dfa572471e37e64c",
            "postgres:16.4-alpine",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ComposeQualificationError, match="immutable digest"):
        qualify_compose(path)


def test_compose_qualification_rejects_default_postgres_password(tmp_path):
    compose = Path("compose.yaml").read_text(encoding="utf-8")
    path = tmp_path / "compose.yaml"
    path.write_text(
        compose.replace(
            "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?set_POSTGRES_PASSWORD_to_a_non-empty_secret}",
            "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-ronin}",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ComposeQualificationError, match="compose contract is missing"):
        qualify_compose(path)
