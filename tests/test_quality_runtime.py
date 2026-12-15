import os
from datetime import UTC, datetime
from typing import cast

import pytest
from studio_core import (
    AssetId,
    AssetRef,
    AssetVersion,
    DataContract,
    QualityRule,
    QualityRuleId,
    QualityRun,
    QualityRunId,
    WorkspaceId,
)
from studio_quality import (
    QualityContractDigestMismatch,
    QualityEvaluationBudget,
    blocking_failures,
    evaluate_contract,
    execute_quality,
    list_quality_runs,
    quality_gate,
    quality_state_summary,
)
from studio_quality.service import QualityExecutionStore

_REF = AssetRef(AssetId("asset-1"), AssetVersion("v1"))


def test_builtin_quality_rules_evaluate_into_immutable_run() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (
            QualityRule(
                QualityRuleId("not-null"), "null", "id not null", blocking=True, field="id"
            ),
            QualityRule(QualityRuleId("unique"), "unique", "id unique", field="id"),
            QualityRule(
                QualityRuleId("range"),
                "range",
                "amount range",
                field="amount",
                parameters=(("min", "0"), ("max", "100")),
            ),
            QualityRule(
                QualityRuleId("domain"),
                "domain",
                "status domain",
                field="status",
                parameters=(("allowed", "new,done"),),
            ),
            QualityRule(
                QualityRuleId("rows"),
                "row_count",
                "row count",
                parameters=(("min", "2"),),
            ),
        ),
    )
    rows = (
        {"id": 1, "amount": 10, "status": "new"},
        {"id": 2, "amount": 20, "status": "done"},
    )
    run = evaluate_contract(contract, rows, run_id=QualityRunId("quality-1"))
    assert run.status == "passed"
    assert run.contract_digest == contract.digest
    assert blocking_failures(contract, run) == ()


def test_quality_gate_fails_closed_when_run_digest_is_stale() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (QualityRule(QualityRuleId("rows"), "row_count", "Rows"),),
    )
    run = evaluate_contract(contract, ({},), run_id=QualityRunId("digest-pinned"))
    revised = DataContract(_REF, "exact", contract.rules, freshness_seconds=3600)

    assert run.contract_digest != revised.digest
    assert quality_gate(revised, run) is False


def test_quality_service_rechecks_contract_before_recording() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (QualityRule(QualityRuleId("rows"), "row_count", "Rows"),),
    )
    revised = DataContract(_REF, "exact", contract.rules, freshness_seconds=3600)

    class SwappingStore:
        reads = 0

        def get_contract(self, _workspace, _asset):
            self.reads += 1
            return contract if self.reads == 1 else revised

        def record_run(self, _workspace, _run, *, _now):
            raise AssertionError("stale evidence must not be recorded")

    with pytest.raises(QualityContractDigestMismatch, match="changed during evaluation"):
        execute_quality(
            SwappingStore(),
            WorkspaceId("workspace-1"),
            _REF,
            ({},),
            run_id=QualityRunId("contract-race"),
            now="2026-10-25T10:00:00.000000Z",
        )


def test_quality_budget_rejects_non_finite_input_before_evaluation() -> None:
    contract = DataContract(_REF, "exact", ())

    with pytest.raises(ValueError, match="not valid bounded JSON data"):
        evaluate_contract(
            contract,
            ({"value": float("nan")},),
            run_id=QualityRunId("non-finite-input"),
        )


def test_unique_rule_handles_nested_unhashable_values_without_pairwise_scan() -> None:
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(QualityRuleId("nested-unique"), "unique", "nested unique", field="value")
    contract = DataContract(_REF, "exact", rules=(rule,))
    rows = tuple({"value": {"items": [index]}} for index in range(2, 3002))
    rows += ({"value": {"items": [True]}}, {"value": {"items": [1]}})

    result = evaluate_rule(rule, rows, contract=contract)

    assert result.status == "failed"
    assert dict(result.observed)["duplicate_count"] == "1"


@pytest.mark.parametrize("invalid", [float("inf"), float("-inf"), float("nan"), "NaN", "Infinity"])
def test_range_rule_rejects_non_finite_observed_values(invalid: object) -> None:
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(
        QualityRuleId("finite-range"),
        "range",
        "finite amount",
        field="amount",
        parameters=(("min", "0"),),
    )
    contract = DataContract(_REF, "exact", rules=(rule,))

    result = evaluate_rule(rule, [{"amount": invalid}], contract=contract)

    assert result.status == "error"
    expected = (
        "quality row 0 is not valid bounded JSON data"
        if isinstance(invalid, float)
        else "field amount must be finite"
    )
    assert result.message == expected


def test_range_rule_rejects_inverted_bounds_as_a_typed_error() -> None:
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(
        QualityRuleId("inverted-range"),
        "range",
        "invalid range",
        field="amount",
        parameters=(("min", "10"), ("max", "1")),
    )
    contract = DataContract(_REF, "exact", rules=(rule,))

    result = evaluate_rule(rule, [{"amount": 5}], contract=contract)

    assert result.status == "error"
    assert result.message == "range min must not exceed range max"


def test_blocking_failure_is_reported() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (QualityRule(QualityRuleId("not-null"), "null", "id not null", blocking=True, field="id"),),
    )
    run = evaluate_contract(
        contract,
        ({"id": None},),
        run_id=QualityRunId("quality-2"),
    )
    assert run.status == "failed"
    assert tuple(result.rule_id.value for result in blocking_failures(contract, run)) == (
        "not-null",
    )


def test_quality_gate_fails_closed_when_a_declared_rule_has_no_result() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (
            QualityRule(QualityRuleId("blocking"), "null", "Blocking", blocking=True, field="id"),
            QualityRule(QualityRuleId("advisory"), "null", "Advisory", field="id"),
        ),
    )
    incomplete = evaluate_contract(
        DataContract(_REF, "exact", (contract.rules[1],)),
        ({"id": 1},),
        run_id=QualityRunId("incomplete"),
    )
    # The run is nominally passed, but omitting a declared blocking check must
    # never be accepted as evidence that the contract passed.
    assert incomplete.status == "passed"
    assert quality_gate(contract, incomplete) is False


def test_quality_evaluator_enforces_rule_and_row_byte_budgets() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (
            QualityRule(QualityRuleId("one"), "row_count", "One"),
            QualityRule(QualityRuleId("two"), "row_count", "Two"),
        ),
    )
    with pytest.raises(ValueError, match="rule budget exceeded"):
        evaluate_contract(
            contract,
            ({},),
            run_id=QualityRunId("too-many-rules"),
            budget=QualityEvaluationBudget(max_rules=1),
        )

    one_rule = DataContract(_REF, "exact", (contract.rules[0],))
    with pytest.raises(ValueError, match="row byte budget exceeded"):
        evaluate_contract(
            one_rule,
            ({"payload": "x" * 32},),
            run_id=QualityRunId("too-large-row"),
            budget=QualityEvaluationBudget(max_row_bytes=16),
        )

    with pytest.raises(ValueError, match="cell budget exceeded"):
        evaluate_contract(
            one_rule,
            ({"left": 1, "right": 2},),
            run_id=QualityRunId("too-many-cells"),
            budget=QualityEvaluationBudget(max_cells=1),
        )


def test_quality_state_uses_persisted_order_instead_of_sorting_run_ids() -> None:
    contract = DataContract(
        _REF, "exact", (QualityRule(QualityRuleId("rows"), "row_count", "Rows"),)
    )
    older = evaluate_contract(contract, ({},), run_id=QualityRunId("z-older"))
    newer = evaluate_contract(contract, ({},), run_id=QualityRunId("a-newer"))

    state = quality_state_summary((older, newer))

    assert state["latest_run_id"] == "a-newer"
    history = cast(list[dict[str, object]], state["history"])
    assert [cast(str, run["run_id"]) for run in history] == ["z-older", "a-newer"]


def test_freshness_uses_contract_default() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (
            QualityRule(
                QualityRuleId("fresh"),
                "freshness",
                "event freshness",
                field="event_time",
            ),
        ),
        freshness_seconds=3600,
    )
    run = evaluate_contract(
        contract,
        ({"event_time": "2026-09-13T09:30:00+00:00"},),
        run_id=QualityRunId("quality-3"),
        now=datetime(2026, 9, 13, 10, 0, tzinfo=UTC),
    )
    assert run.status == "passed"


def test_custom_python_expression_uses_bounded_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pytest-cov's multiprocessing bootstrap can consume the sandbox's full
    # execution budget before this tiny predicate starts. Coverage of the
    # parent evaluator remains active; the isolated worker is outside this
    # test's coverage contract.
    for name in tuple(os.environ):
        if name.startswith("COV_CORE_") or name in {
            "COVERAGE_FILE",
            "COVERAGE_PROCESS_START",
        }:
            monkeypatch.delenv(name)

    contract = DataContract(
        _REF,
        "exact",
        (
            QualityRule(
                QualityRuleId("safe-python"),
                "custom_python",
                "positive amounts",
                parameters=(("expression", "all(row['amount'] > 0 for row in rows)"),),
            ),
        ),
    )
    run = evaluate_contract(
        contract,
        ({"amount": 1}, {"amount": 2}),
        run_id=QualityRunId("quality-python"),
    )
    assert run.status == "passed"


def test_custom_execution_kinds_fail_explicitly_not_silently() -> None:
    contract = DataContract(
        _REF,
        "exact",
        (QualityRule(QualityRuleId("sql"), "custom_sql", "custom SQL"),),
    )
    run = evaluate_contract(contract, (), run_id=QualityRunId("quality-4"))
    assert run.status == "error"
    assert run.results[0].message == "custom_sql execution is not enabled in the built-in evaluator"


def test_quality_history_is_exposed_through_service_boundary() -> None:
    run = evaluate_contract(
        DataContract(_REF, "exact", (QualityRule(QualityRuleId("rows"), "row_count", "rows"),)),
        ({"id": 1},),
        run_id=QualityRunId("quality-history-1"),
    )

    class Store:
        def list_runs(self, workspace_id: WorkspaceId, ref: AssetRef) -> tuple[QualityRun, ...]:
            assert workspace_id == WorkspaceId("workspace-1")
            assert ref == _REF
            return (run,)

    assert list_quality_runs(
        cast(QualityExecutionStore, Store()), WorkspaceId("workspace-1"), _REF
    ) == (run,)


def test_referential_rule_uses_injected_reference_values() -> None:
    from studio_core import AssetId, AssetRef, AssetVersion, DataContract, QualityRule
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(
        QualityRuleId("fk"), "referential", "customer reference", blocking=True, field="customer_id"
    )
    contract = DataContract(AssetRef(AssetId("orders"), AssetVersion("1")), "exact", rules=(rule,))
    result = evaluate_rule(
        rule,
        [{"customer_id": "ok"}, {"customer_id": "bad"}],
        contract=contract,
        reference_values=lambda _rule: ("ok",),
    )
    assert result.status == "failed"
    assert result.observed == (("reference_count", "1"), ("violation_count", "1"))


def test_custom_sql_rule_uses_injected_sandboxed_predicate() -> None:
    from studio_core import QualityRule
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(QualityRuleId("sql"), "custom_sql", "row predicate", field=None)
    contract = DataContract(_REF, "exact", rules=(rule,))
    result = evaluate_rule(
        rule, [{"id": 1}], contract=contract, custom_sql=lambda _rule, rows: len(rows) == 1
    )
    assert result.status == "passed"


def test_custom_python_rule_uses_injected_sandboxed_predicate() -> None:
    from studio_quality.evaluator import evaluate_rule

    rule = QualityRule(QualityRuleId("python"), "custom_python", "row predicate")
    contract = DataContract(_REF, "exact", rules=(rule,))
    result = evaluate_rule(
        rule, [{"id": 1}], contract=contract, custom_python=lambda _rule, rows: rows[0]["id"] == 1
    )
    assert result.status == "passed"


def test_quality_contract_and_result_round_trip_preserves_sorted_pairs() -> None:
    from studio_core import QualityResult

    rule = QualityRule(
        QualityRuleId("parameters"),
        "custom_python",
        "safe rule",
        parameters=(("z", "last"), ("a", "first")),
    )
    contract = DataContract(_REF, "full", rules=(rule,), freshness_seconds=60)
    assert DataContract.from_json(contract.to_json()) == contract
    run = evaluate_contract(contract, ({},), run_id=QualityRunId("round-trip-run"))
    assert QualityRun.from_json(run.to_json()) == run
    legacy_payload = run.to_payload()
    legacy_payload.pop("contract_digest")
    assert QualityRun.from_payload(legacy_payload).contract_digest is None
    result = QualityResult(QualityRuleId("parameters"), "passed", (("z", "last"), ("a", "first")))
    assert QualityResult.from_payload(result.to_payload()) == result


def test_quality_contract_rejects_duplicate_or_invalid_sensitive_parameters() -> None:
    from studio_core import QualityResult

    with pytest.raises(ValueError, match="unique"):
        QualityRule(
            QualityRuleId("duplicate"),
            "domain",
            "duplicate",
            parameters=(("x", "1"), ("x", "2")),
        )
    with pytest.raises(ValueError, match="credential-bearing"):
        QualityRule(
            QualityRuleId("secret"),
            "domain",
            "secret",
            parameters=(("Api_Token", "secret"),),
        )
    with pytest.raises(ValueError, match="freshness_seconds"):
        DataContract(_REF, "exact", freshness_seconds=0)
    with pytest.raises(ValueError, match="quality result message"):
        QualityResult(QualityRuleId("bad"), "error", message=" bad ")


@pytest.mark.parametrize("credential_key", ["password", "secret", "token", "credential", "api_key"])
def test_quality_parameters_reject_each_credential_marker_case_insensitively(
    credential_key: str,
) -> None:
    with pytest.raises(ValueError, match="credential-bearing"):
        QualityRule(
            QualityRuleId("credential-marker"),
            "custom_python",
            "credential marker",
            parameters=((credential_key.upper(), "redacted"),),
        )


@pytest.mark.parametrize("invalid", ["bad\rvalue", "bad\x00value"])
def test_quality_text_rejects_carriage_returns_and_nul_bytes(invalid: str) -> None:
    with pytest.raises(ValueError, match="single-line"):
        QualityRule(QualityRuleId(invalid), "null", "valid name")

    with pytest.raises(ValueError, match="single-line"):
        QualityRule(
            QualityRuleId("valid-id"),
            "null",
            invalid,
        )


@pytest.mark.parametrize(
    "credential_key",
    ["password", "secret", "token", "credential", "api_key"],
)
def test_quality_observed_values_reject_sensitive_keys_case_insensitively(
    credential_key: str,
) -> None:
    from studio_core import QualityResult

    with pytest.raises(
        ValueError,
        match="^quality observed values must not contain credential-bearing keys$",
    ):
        QualityResult(
            QualityRuleId("observed-sensitive"),
            "passed",
            ((credential_key.upper(), "redacted"),),
        )


def test_quality_pair_contract_sorts_and_preserves_distinct_keys() -> None:
    from studio_core import QualityResult

    result = QualityResult(
        QualityRuleId("observed"),
        "passed",
        (("zeta", "last"), ("alpha", "first")),
    )
    assert result.observed == (("alpha", "first"), ("zeta", "last"))
