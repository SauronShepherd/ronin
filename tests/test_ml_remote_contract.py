import pytest
from studio_ml.backends import (
    RemoteRetryPolicy,
    RemoteTrainingRequest,
    RemoteTrainingResult,
    RemoteTransientError,
)


def test_remote_training_contract_validates_limits_and_identity() -> None:
    request = RemoteTrainingRequest("dataset://x", "lab", 1, "spark.gbt", idempotency_key="k")
    assert request.timeout_seconds == 3600
    result = RemoteTrainingResult("run-1", "artifact://x", "sha256:" + "a" * 64, "queued")
    assert result.status == "queued"
    with pytest.raises(ValueError, match="idempotency"):
        RemoteTrainingRequest("dataset://x", "lab", 1, "spark.gbt")
    assert RemoteTransientError().retryable is True
    policy = RemoteRetryPolicy(max_attempts=4, initial_delay_seconds=2, max_delay_seconds=5)
    assert [policy.delay_for(attempt) for attempt in range(1, 5)] == [2, 4, 5, 5]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": 17},
        {"max_attempts": True},
        {"initial_delay_seconds": float("nan")},
        {"max_delay_seconds": float("inf")},
    ],
)
def test_remote_retry_policy_rejects_unbounded_or_non_finite_limits(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="retry policy"):
        RemoteRetryPolicy(**kwargs)


@pytest.mark.parametrize(
    "digest",
    ["sha256:x", "sha256:" + "g" * 64, "sha256:" + "A" * 64, "sha256:" + "a" * 63],
)
def test_succeeded_remote_result_requires_full_lowercase_sha256(digest: str) -> None:
    with pytest.raises(ValueError, match="64 lowercase hexadecimal"):
        RemoteTrainingResult("run-1", "artifact://x", digest, "succeeded")


def test_succeeded_remote_result_accepts_full_lowercase_sha256() -> None:
    result = RemoteTrainingResult("run-1", "artifact://x", "sha256:" + "a" * 64, "succeeded")
    assert result.status == "succeeded"


@pytest.mark.parametrize("status", ["queued", "running", "failed", "cancelled"])
def test_non_success_remote_result_also_requires_full_lowercase_sha256(status: str) -> None:
    with pytest.raises(ValueError, match="64 lowercase hexadecimal"):
        RemoteTrainingResult("run-1", "artifact://x", "sha256:abc", status)
