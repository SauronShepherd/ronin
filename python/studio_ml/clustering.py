"""Dependency-free, deterministic K-Means primitives for ML Studio."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite

MAX_KMEANS_CLUSTERS = 32
MAX_KMEANS_FEATURES = 256
MAX_KMEANS_ITERATIONS = 10_000


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("clustering feature values must be numeric")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("clustering feature values must be finite") from exc
    if not isfinite(number):
        raise ValueError("clustering feature values must be finite")
    return number


@dataclass(frozen=True, slots=True)
class KMeansModel:
    centroids: tuple[tuple[float, ...], ...]
    iterations: int

    def __post_init__(self) -> None:
        try:
            centroids = tuple(
                tuple(_number(value) for value in centroid) for centroid in self.centroids
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("K-Means centroids must be finite numeric vectors") from exc
        if not 2 <= len(centroids) <= MAX_KMEANS_CLUSTERS:
            raise ValueError(
                f"K-Means centroids must contain 2 to {MAX_KMEANS_CLUSTERS} clusters"
            )
        dimension = len(centroids[0])
        if not 1 <= dimension <= MAX_KMEANS_FEATURES:
            raise ValueError(
                f"K-Means centroids must contain 1 to {MAX_KMEANS_FEATURES} features"
            )
        if any(len(centroid) != dimension for centroid in centroids):
            raise ValueError("K-Means centroids must have a rectangular shape")
        if (
            not isinstance(self.iterations, int)
            or isinstance(self.iterations, bool)
            or not 1 <= self.iterations <= MAX_KMEANS_ITERATIONS
        ):
            raise ValueError(
                f"K-Means iterations must be between 1 and {MAX_KMEANS_ITERATIONS}"
            )
        object.__setattr__(self, "centroids", centroids)

    @classmethod
    def from_artifact(cls, payload: Mapping[str, object]) -> "KMeansModel":
        """Restore a K-Means model only from the exact bounded artifact shape."""

        if set(payload) != {"schema", "algorithm", "centroids", "iterations"}:
            raise ValueError("K-Means artifact fields are invalid")
        if payload.get("schema") != "ronin.ml-kmeans/v1" or payload.get("algorithm") != "kmeans":
            raise ValueError("K-Means artifact schema is invalid")
        centroids = payload.get("centroids")
        iterations = payload.get("iterations")
        if (
            not isinstance(centroids, list)
            or not all(isinstance(centroid, list) for centroid in centroids)
            or not isinstance(iterations, int)
            or isinstance(iterations, bool)
        ):
            raise ValueError("K-Means artifact has invalid model data")
        try:
            return cls(
                tuple(tuple(_number(value) for value in centroid) for centroid in centroids),
                iterations,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("K-Means artifact has invalid model data") from exc

    @classmethod
    def from_artifact_bytes(cls, artifact_bytes: bytes) -> "KMeansModel":
        """Decode a K-Means artifact without accepting non-finite JSON constants."""

        import json

        def reject_constant(value: str) -> None:
            raise ValueError(f"non-finite JSON constant {value!r} is not permitted")

        try:
            payload = json.loads(
                artifact_bytes.decode("utf-8"), parse_constant=reject_constant
            )
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("K-Means artifact is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("K-Means artifact must be a JSON object")
        return cls.from_artifact(payload)

    def predict(
        self, rows: Sequence[Mapping[str, object]], features: tuple[str, ...]
    ) -> tuple[int, ...]:
        if not 1 <= len(features) <= MAX_KMEANS_FEATURES:
            raise ValueError("K-Means prediction features are outside the configured limit")
        if len(features) != len(self.centroids[0]):
            raise ValueError("K-Means prediction features do not match centroid dimensions")
        matrix = [[_number(row[name]) for name in features] for row in rows]
        return tuple(_nearest(vector, self.centroids) for vector in matrix)

    def to_artifact(self) -> dict[str, object]:
        return {
            "schema": "ronin.ml-kmeans/v1",
            "algorithm": "kmeans",
            "centroids": [list(item) for item in self.centroids],
            "iterations": self.iterations,
        }


def _distance(left: Sequence[float], right: Sequence[float]) -> float:
    return sum((a - b) ** 2 for a, b in zip(left, right, strict=True))


def _nearest(vector: Sequence[float], centroids: Sequence[Sequence[float]]) -> int:
    return min(
        range(len(centroids)), key=lambda index: (_distance(vector, centroids[index]), index)
    )


def fit_kmeans(
    rows: Sequence[Mapping[str, object]],
    features: tuple[str, ...],
    clusters: int,
    *,
    max_iterations: int = 100,
) -> KMeansModel:
    if (
        not isinstance(clusters, int)
        or isinstance(clusters, bool)
        or clusters < 2
        or clusters > min(len(rows), MAX_KMEANS_CLUSTERS)
    ):
        raise ValueError(
            f"K-Means clusters must be between 2 and {MAX_KMEANS_CLUSTERS} "
            "and no more than row count"
        )
    if (
        not features
        or len(features) > MAX_KMEANS_FEATURES
        or len(features) != len(set(features))
        or any(not isinstance(feature, str) or not feature.strip() for feature in features)
    ):
        raise ValueError("K-Means requires unique bounded feature names")
    if (
        not isinstance(max_iterations, int)
        or isinstance(max_iterations, bool)
        or not 1 <= max_iterations <= MAX_KMEANS_ITERATIONS
    ):
        raise ValueError(
            f"K-Means iterations must be between 1 and {MAX_KMEANS_ITERATIONS}"
        )
    matrix = [[_number(row[name]) for name in features] for row in rows]
    centroids = [tuple(vector) for vector in matrix[:clusters]]
    for iteration in range(1, max_iterations + 1):
        assignments = [_nearest(vector, centroids) for vector in matrix]
        updated: list[tuple[float, ...]] = []
        for cluster in range(clusters):
            members = [matrix[index] for index, value in enumerate(assignments) if value == cluster]
            updated.append(
                tuple(
                    sum(vector[column] for vector in members) / len(members)
                    for column in range(len(features))
                )
                if members
                else centroids[cluster]
            )
        if updated == centroids:
            return KMeansModel(tuple(updated), iteration)
        centroids = updated
    return KMeansModel(tuple(centroids), max_iterations)


def inertia(
    model: KMeansModel, rows: Sequence[Mapping[str, object]], features: tuple[str, ...]
) -> float:
    return sum(
        _distance([_number(row[name]) for name in features], model.centroids[cluster])
        for row, cluster in zip(rows, model.predict(rows, features), strict=True)
    )


def calinski_harabasz(
    model: KMeansModel, rows: Sequence[Mapping[str, object]], features: tuple[str, ...]
) -> float:
    """Return the deterministic Calinski-Harabasz clustering score."""

    if len(rows) <= len(model.centroids):
        raise ValueError("Calinski-Harabasz requires more rows than clusters")
    matrix = [[_number(row[name]) for name in features] for row in rows]
    assignments = model.predict(rows, features)
    global_mean = tuple(
        sum(vector[column] for vector in matrix) / len(matrix) for column in range(len(features))
    )
    counts = [0] * len(model.centroids)
    within = 0.0
    for vector, cluster in zip(matrix, assignments, strict=True):
        counts[cluster] += 1
        within += _distance(vector, model.centroids[cluster])
    between = sum(
        count * _distance(centroid, global_mean)
        for count, centroid in zip(counts, model.centroids, strict=True)
    )
    if within == 0.0:
        return 1e300 if between > 0.0 else 0.0
    return (between / (len(model.centroids) - 1)) / (within / (len(rows) - len(model.centroids)))


__all__ = ["KMeansModel", "calinski_harabasz", "fit_kmeans", "inertia"]
