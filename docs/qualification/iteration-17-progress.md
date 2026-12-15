# Iteración 17 — progreso

Estado: `PASS_COMPLETED_WITH_BLOCKERS`

Esta hoja registra únicamente evidencia ejecutada en el checkout actual. No
representa una cualificación de release.

| Feature | Revisión | Resultado | Evidencia |
| --- | --- | --- | --- |
| F01 | Durable execution, leases, heartbeat, cancelación y workers | 38 passed | Suites focales de ejecución y `tests/test_qualification_receipt_audit.py` |
| F02 | Workspaces, proyectos, Git, source control y manifests | 128 passed, 3 skipped | Suites focales de proyectos y control de versiones |
| F03 | Connectors, checkpoints, S3 y HTTP JSON | 127 passed | Suites focales de conectores y checkpoints |
| F04 | SQL, query engine, QueryFlux y lakehouse | 170 passed | Suites focales de SQL y query engine |
| F05 | Data Engineering Studio, pipelines, notebooks y SQL editor | 143 passed | Suites focales de Data Engineering |
| F06 | Scheduler, workflows, backfills, cron y eventos | 233 passed | Suites focales de scheduler y workflow |
| F07 | Catalog, lineage, OpenLineage y assets | 268 passed | Suites focales de catalog y lineage |
| F08 | Ontology, knowledge graph y graph runtime | 195 passed | Suites focales de ontology y graph |
| F09 | Graph intelligence y RQL | 126 passed | Suites focales de graph y RQL |
| F10 | Data quality y contracts | 581 passed, 1 skipped | Suites focales de quality y contracts |
| F11 | ML y MLOps | 301 passed | Suites focales de ML y MLOps |
| F12 | Semantic models, dashboards y métricas | 34 passed | Suites focales de semantic y dashboards |
| F13 | Streaming, Kafka y realtime | 61 passed, 1 skipped | Suites focales de streaming |
| F14 | Observability, alertas, FinOps, Prometheus y OTLP | 48 passed | Suites focales de observability |
| F15 | Security, audit, roles, secrets y governance | 270 passed, 2 skipped | Suites focales de seguridad |
| F16 | Deployment, Docker, Helm y operations | 48 passed, 1 skipped | Suites focales de deployment |
| F17 | Ronin Bundle, artifacts y portabilidad | 315 passed, 1 skipped | Suites focales de bundle y artifacts |
| F18-F22 | Migration Studio, Fabric, Databricks, Foundry/AIP y Dataiku | 91 passed | Suites focales de migration |
| F23-F24 | Cloud Studio, Govern Studio y synthetic data | 117 passed | Suites focales de cloud, govern y synthetic |
| F25 | Performance Studio y benchmarks | 23 passed | Suites focales de performance |
| F26 | CLI, SDK, API, OpenAPI y routes | 114 passed | Suites focales de CLI, SDK y API |
| F27 | Plugin runtime y Ronin Pro | 203 passed | Suites focales de plugins y runtime |
| F28-F29 | Web Studio, publicación y public package | 436 passed, 1 skipped | Suites focales de web y publicación |
| F30 | Testing, qualification, receipts y release | 590 passed | Suites focales de release y qualification |

## Cambios implementados

- La auditoría `tools.qualification_receipt_audit` admite los scopes `all`,
  `candidates`, `families` y `daily`.
- Se añadió el target `qualification-receipt-audit-candidates`.
- Se documentó la diferencia entre la auditoría histórica estricta y la
  auditoría del corpus actual de candidatos.
- Se añadieron pruebas para comprobar que el scope de candidatos no relaja el
  comportamiento fail-closed del scope histórico.

## Estado de evidencia de receipts

- Auditoría estricta del corpus completo: 2.927 analizados, 98 válidos,
  2.829 inválidos y 56 referencias rotas.
- Auditoría del corpus de candidatos: 68 válidos por esquema y binding, con
  50 referencias rotas a evidencias temporales. El comando mantiene salida de
  fallo por esas referencias.
- No se ha modificado ni eliminado evidencia histórica.

## Bloqueos

- Evidencias temporales de candidatos no disponibles.
- Receipts diarios históricos con esquemas anteriores o campos incompletos.
- Tres pruebas de F02 omitidas por symlinks y modos POSIX en Windows.

## Validación transversal

- Ruff format: passed, 3.972 archivos revisados.
- Ruff check: passed.
- `git diff --check`: passed.
- OpenAPI snapshot: passed.
- Route consistency: passed para 200 operaciones.
- Capability status: válido.
- Studio surface: 129/242, passed.
- Studio web audit: 72 archivos, 0 fallos.
- Studio budget: auditado sin errores.
- Suite global sin `tests/perf`: 4.768 passed, 90 skipped, 0 failed.
- `make check`: no ejecutable porque `make.exe` no está instalado en Windows.
  Sus componentes disponibles se ejecutaron directamente.

## Cierre de la pasada

La revisión integral de las 30 features está completa. Los skips de la suite
global corresponden a servicios externos no configurados, Docker opt-in,
symlinks/modos POSIX en Windows, child watchers POSIX y lanes externas de
Spark/SDP. No se observó un fallo funcional reproducible en esta pasada.

La pasada permanece con bloqueos por evidencia de release. El siguiente paso
es iniciar la pasada 18 sobre F01, conservando el scope específico de
completitud funcional y requisitos.

