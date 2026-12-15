import pytest
from studio_ml.clustering import KMeansModel, calinski_harabasz, fit_kmeans, inertia


def test_kmeans_is_deterministic_and_emits_declarative_artifact() -> None:
    rows = [{"x": value} for value in (0.0, 0.2, 9.8, 10.0)]
    model = fit_kmeans(rows, ("x",), 2)
    assert model == fit_kmeans(rows, ("x",), 2)
    assert model.to_artifact()["schema"] == "ronin.ml-kmeans/v1"
    assert len(set(model.predict(rows, ("x",)))) == 2
    assert inertia(model, rows, ("x",)) < 1.0
    assert calinski_harabasz(model, rows, ("x",)) == pytest.approx(4802.0)


def test_kmeans_model_and_iteration_limits_fail_closed() -> None:
    rows = [{"x": value} for value in (0.0, 0.2, 9.8, 10.0)]
    with pytest.raises(ValueError, match="iterations"):
        fit_kmeans(rows, ("x",), 2, max_iterations=0)
    with pytest.raises(ValueError, match="rectangular"):
        KMeansModel(((0.0,), (1.0, 2.0)), 1)
    with pytest.raises(ValueError, match="valid JSON"):
        KMeansModel.from_artifact_bytes(
            b'{"algorithm":"kmeans","centroids":[[NaN],[1.0]],'
            b'"iterations":1,"schema":"ronin.ml-kmeans/v1"}'
        )
