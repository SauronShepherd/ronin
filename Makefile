.PHONY: check format lint lint-openapi typecheck architecture gates-negative route-consistency studio-surface web-lint web-budget browser-audit web-test-deps ui-installed ui-a11y ui-e2e-headed ui-e2e-debug test test-postgres qualification-receipt-audit-candidates \
	coverage-t1 coverage-t2 coverage-t3 coverage-t4 coverage-broker coverage-storage-files coverage-storage-files-full coverage-tools coverage-release-gates performance \
	canonical-json-check runner-protocol-check dependency-surfaces-check agent-skills-validate agent-skills-package \
	release-sbom release-provenance

web-test-deps:
	node web-tests/ensure-dependencies.mjs

ui-e2e: web-test-deps
	npm --prefix web-tests test

ui-e2e-headed: web-test-deps
	npm --prefix web-tests run test:headed

ui-e2e-debug: web-test-deps
	npm --prefix web-tests run test:debug

release-evidence-validate:
	$(PYTHON) -m tools.release_evidence validate $(BUNDLE)

release-evidence-merge:
	$(PYTHON) -m tools.release_evidence merge $(OUTPUT) $(BUNDLES)

release-evidence-verdict:
	$(PYTHON) -m tools.release_evidence verdict $(BUNDLE) $(REQUIRED_GATES)

release-sbom:
	$(PYTHON) -m tools.generate_release_sbom --artifact-identity "$(ARTIFACT_IDENTITY)" --requirements-lock "$(REQUIREMENTS_LOCK)" --project-file pyproject.toml --output "$(SBOM)"

release-provenance:
	$(PYTHON) -m tools.generate_release_provenance --artifact-identity "$(ARTIFACT_IDENTITY)" --build-command "$(BUILD_COMMAND)" --started-on "$(BUILD_STARTED_ON)" --finished-on "$(BUILD_FINISHED_ON)" --toolchain-json "$(TOOLCHAIN_JSON)" --output "$(PROVENANCE)"

cloud-studio-floci:
	$(PYTHON) -m tools.cloud_studio_floci_qualification $(ARGS)

capability-status-check:
	$(PYTHON) -m tools.capability_status docs/product/public-v1-status.json

qualification-receipt-audit-candidates:
	$(PYTHON) -m tools.qualification_receipt_audit --scope candidates

agent-skills-validate:
	PYTHONPATH=python $(PYTHON) -m studio_cli.entrypoint skills validate --json

agent-skills-package:
	PYTHONPATH=python $(PYTHON) -m studio_cli.entrypoint skills package --output "$(AGENT_SKILLS_OUTPUT)"

AGENT_SKILLS_OUTPUT ?= .tmp-agent-skills-dist
RONIN_QUALIFICATION_OUTPUT ?= .tmp-qualification

CODE_PATHS := python tests tools packages docker

# Unix installations commonly expose only ``python3`` while Windows Python
# installations conventionally expose ``python``. Callers may override this
# with ``make PYTHON=/path/to/python <target>``.
ifeq ($(OS),Windows_NT)
PYTHON ?= python
else
PYTHON ?= python3
endif

check: format lint lint-openapi typecheck architecture gates-negative route-consistency studio-surface web-lint web-budget canonical-json-check runner-protocol-check dependency-surfaces-check capability-status-check agent-skills-validate test performance

lint-openapi:
	$(PYTHON) -m tools.openapi_snapshot

route-consistency:
	PYTHONPATH=python $(PYTHON) -m tools.route_consistency

studio-surface:
	$(PYTHON) -m tools.studio_surface

web-lint:
	$(PYTHON) -m tools.studio_web_audit

web-budget:
	$(PYTHON) -m tools.studio_budget --check

browser-audit:
	@$(PYTHON) -c "import playwright" 2>NUL || (echo Playwright is required for browser-audit && exit /b 1)
	$(PYTHON) tools/browser_audit.py $${RONIN_STUDIO_AUDIT_URL:-http://127.0.0.1:8080/studio/}

ui-installed:
	$(PYTHON) -c "from pathlib import Path; Path(r'$(RONIN_QUALIFICATION_OUTPUT)/installed-artifact').mkdir(parents=True, exist_ok=True)"
	$(PYTHON) -m build --wheel --outdir "$(RONIN_QUALIFICATION_OUTPUT)/installed-artifact"
	$(PYTHON) tools/installed_studio_browser_smoke.py "$(RONIN_QUALIFICATION_OUTPUT)"/installed-artifact/*.whl --output "$(RONIN_QUALIFICATION_OUTPUT)/installed-artifact/browser-smoke.json"

ui-a11y: web-test-deps
	$(PYTHON) -c "from pathlib import Path; Path(r'$(RONIN_QUALIFICATION_OUTPUT)/a11y').mkdir(parents=True, exist_ok=True)"
	$(PYTHON) -m build --wheel --outdir "$(RONIN_QUALIFICATION_OUTPUT)/a11y"
	$(PYTHON) -m tools.installed_studio_a11y "$(RONIN_QUALIFICATION_OUTPUT)"/a11y/*.whl --output "$(RONIN_QUALIFICATION_OUTPUT)/a11y/accessibility.json"

format:
	ruff format --check $(CODE_PATHS)

lint:
	ruff check $(CODE_PATHS)

typecheck:
	$(PYTHON) -m mypy python tools packages/pyronin/src docker

architecture:
	$(PYTHON) -m tools.architecture_gate python

gates-negative:
	$(PYTHON) -m tools.gates_negative

canonical-json-check:
	@command -v go >/dev/null 2>&1 || { echo "go toolchain required for canonical JSON cross-language check"; exit 1; }
	go run tools/canonical_json_check.go tests/golden/canonical_json_v1.json

dependency-surfaces-check:
	$(PYTHON) -m tools.dependency_surfaces

runner-protocol-check:
	@command -v go >/dev/null 2>&1 || { echo "go toolchain required for runner protocol check"; exit 1; }
	go run tools/runner_protocol_check.go tests/golden/runner_protocol_v1.json

test:
	$(PYTHON) -m pytest --ignore=tests/perf --cov --cov-branch --cov-report=
	$(MAKE) coverage-t1 coverage-t2 coverage-t3 coverage-t4 coverage-broker coverage-storage-files coverage-tools coverage-release-gates

test-postgres:
	# Full local gate: run the same suite with the PostgreSQL service/DSN configured,
	# then include the provider-backed storage adapters in the per-file ratchet.
	$(PYTHON) -m pytest --ignore=tests/perf --cov --cov-branch --cov-report=
	$(MAKE) coverage-t1 coverage-t2 coverage-t3 coverage-t4 coverage-broker coverage-storage-files-full coverage-tools coverage-release-gates

performance:
	$(PYTHON) -m pytest tests/perf -q

coverage-t1:
	# Core contracts currently qualify at 82%; keep an explicit regression margin.
	coverage report --fail-under=80 \
		--include="*/studio_core/*,*/studio_notebook/*,*/studio_orchestrator/*"

coverage-t2:
	# PostgreSQL adapters are qualified by the PostgreSQL-backed per-file gate.
	# Keep the service-free package floor independent from these adapters.
	coverage report --fail-under=70 \
		--include="*/studio_kernel/*,*/studio_runners/*,*/studio_storage/*,*/studio_vcs/*,*/studio_worker/*" \
		--omit="*/studio_storage/postgres_*.py"

coverage-t3:
	# Keep package-specific floors for the three distinct platform layers.
	coverage report --fail-under=75 \
		--include="*/studio_execution/*,*/studio_server/*,*/studio_cli/*" \
		--omit="*/studio_server/control_plane.py"
	coverage report --fail-under=65 --include="*/pyronin/*"
	coverage report --fail-under=35 --include="*/studio_server/control_plane.py"

coverage-t4:
	# Public v1 domain packages currently qualify at 65%; keep a five-point regression margin.
	coverage report --fail-under=60 \
		--include="*/studio_connectors/*,*/studio_finops/*,*/studio_lakehouse/*,*/studio_ml/*,*/studio_migration/*,*/studio_observability/*,*/studio_quality/*,*/studio_security/*,*/studio_semantic/*,*/studio_sql/*,*/studio_streaming/*"

coverage-broker:
	# The Docker-authority broker currently measures 49%; keep a five-point regression margin.
	coverage report --fail-under=45 --include="*/studio_runner_broker/*"

coverage-tools:
	# Release and qualification tools are measured separately from product tiers.
	coverage report --fail-under=60 --include="*/tools/*.py"

coverage-release-gates:
	# Keep all release-decision and candidate-evidence tools at the T2 90% line-coverage floor.
	coverage report --fail-under=90 --include="*/tools/v01_acceptance_gate.py,*/tools/aggregate_release_evidence.py,*/tools/artifact_qualification.py,*/tools/license_qualification.py,*/tools/generate_sbom.py,*/tools/generate_release_sbom.py,*/tools/generate_release_provenance.py,*/tools/normalize_release_sdist.py,*/tools/supply_chain_evidence.py,*/tools/bind_container_sbom.py,*/tools/mutation_gate.py,*/tools/release_evidence.py,*/tools/emit_release_evidence.py,*/tools/artifact_identity.py"

coverage-storage-files:
	coverage json --include="*/studio_storage/*" -o coverage-storage.json
	$(PYTHON) -m tools.coverage_file_gate coverage-storage.json python/studio_storage \
		--exclude=postgres_core.py \
		--exclude=postgres_jobs.py \
		--exclude=postgres_ml.py \
		--exclude=postgres_workflow.py \
		--exclude=postgres_scheduler.py \
		--exclude=postgres_scheduler_backfills.py \
		--exclude=postgres_scheduler_leadership.py \
		--exclude=postgres_scheduler_schedule.py \
		--exclude=postgres_quality.py \
		--threshold=80 \
		--ratchet-margin=2.1 \
		--baseline=backup.py=76.00 \
		--baseline=bundle_workflow_import.py=77.55 \
		--baseline=connections.py=64.44 \
		--baseline=environments.py=75.51 \
		--baseline=local_files.py=77.22 \
		--baseline=ml.py=76.68 \
		--baseline=ontology.py=76.35 \
		--baseline=s3_artifacts.py=74.20 \
		--baseline=scheduler_backfill.py=65.91 \
		--baseline=scheduler_backfill_runtime.py=69.11 \
		--baseline=scheduler_cancellation.py=71.75 \
		--baseline=scheduler_controller.py=73.94 \
		--baseline=scheduler_events.py=75.30 \
		--baseline=scheduler_execution.py=70.49 \
		--baseline=scheduler_fencing.py=77.41 \
		--baseline=scheduler_leadership.py=76.28 \
		--baseline=scheduler_schedule.py=74.00 \
		--baseline=scheduler_timeout.py=66.70 \
		--baseline=workspaces.py=74.31

coverage-storage-files-full:
	# Opt-in provider-backed lane: this includes PostgreSQL adapters and requires
	# real PostgreSQL integration coverage; the service-free local gate above
	# deliberately excludes those files and is the lane used by make test.
	coverage json --include="*/studio_storage/*" -o coverage-storage.json
	$(PYTHON) -m tools.coverage_file_gate coverage-storage.json python/studio_storage \
		--threshold=80 \
		--ratchet-margin=2.1 \
		--baseline=backup.py=76.00 \
		--baseline=bundle_workflow_import.py=77.55 \
		--baseline=connections.py=64.44 \
		--baseline=environments.py=75.51 \
		--baseline=local_files.py=77.22 \
		--baseline=ml.py=76.68 \
		--baseline=postgres_ml.py=77.77 \
		--baseline=ontology.py=76.35 \
		--baseline=postgres_core.py=67.28 \
		--baseline=postgres_jobs.py=73.01 \
		--baseline=s3_artifacts.py=74.20 \
		--baseline=scheduler_backfill.py=65.91 \
		--baseline=scheduler_backfill_runtime.py=69.11 \
		--baseline=scheduler_cancellation.py=71.75 \
		--baseline=scheduler_controller.py=73.94 \
		--baseline=scheduler_events.py=75.30 \
		--baseline=scheduler_execution.py=70.49 \
		--baseline=scheduler_fencing.py=77.41 \
		--baseline=scheduler_leadership.py=76.28 \
		--baseline=scheduler_schedule.py=74.00 \
		--baseline=scheduler_timeout.py=66.70 \
		--baseline=workspaces.py=74.31
	@rm -f coverage-storage.json
