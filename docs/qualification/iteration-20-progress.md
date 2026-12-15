# Iteración 20 — progreso

Estado: `IN_PROGRESS`

Foco: fiabilidad, concurrencia, cancelación, leases, heartbeat, fencing,
recuperación y operación prolongada.

| Feature | Revisión | Resultado | Estado |
| --- | --- | --- | --- |
| F01 | Durable execution, concurrencia, cancelación, leases y recuperación | 79 passed | VERIFIED_LOCALLY |
| F02 | Workspaces, proyectos, Git, source control y persistencia | 189 passed, 3 skipped | VERIFIED_LOCALLY |
| F03 | Connectors, checkpoints, S3, HTTP JSON y recuperación | 185 passed, 4 skipped | VERIFIED_LOCALLY |
| F04 | SQL, query engine, QueryFlux, lakehouse y timeouts | 170 passed | VERIFIED_LOCALLY |
| F05 | Data Engineering Studio, pipelines, notebooks y SQL editor | 143 passed | VERIFIED_LOCALLY |
| F06 | Scheduler, workflows, backfills, cron y eventos | 233 passed | VERIFIED_LOCALLY |
| F07 | Catalog, lineage, OpenLineage y assets | 268 passed | VERIFIED_LOCALLY |
| F08 | Ontology, knowledge graph y graph runtime | 195 passed | VERIFIED_LOCALLY |
| F09 | Graph intelligence y RQL | 126 passed | VERIFIED_LOCALLY |
| F10 | Data quality y contracts | 581 passed, 1 skipped | VERIFIED_LOCALLY |
| F11 | ML y MLOps | 301 passed | VERIFIED_LOCALLY |
| F12 | Semantic models, dashboards y métricas | 34 passed | VERIFIED_LOCALLY |
| F13-F16 | Streaming, observability, FinOps, security, governance y deployment | 436 passed, 3 skipped | VERIFIED_LOCALLY |
| F17-F25 | Bundle, portabilidad, migraciones, Cloud/Govern y Performance | 540 passed, 1 skipped | VERIFIED_LOCALLY |
| F26-F29 | CLI, SDK, API, plugins, Web Studio y publicación | 203 passed y 436 passed, 1 skipped | VERIFIED_LOCALLY |
| F30 | Testing, qualification, receipts y release | 1 reproducible-en-aislamiento, 1 flake bajo carga paralela | FLAKE_DIAGNOSED |

## Criterios adicionales

- Las transiciones deben ser idempotentes y persistirse antes de publicar
  eventos dependientes.
- Un propietario antiguo debe quedar impedido por fencing después de perder
  el lease.
- Cancelación y heartbeat deben progresar bajo I/O no relacionado bloqueado.
- Reclaim y resume no deben duplicar estados terminales, resultados ni
  evidencia.
- Los fallos de timing deben diferenciarse de defectos reproducibles.

F01 no presenta un defecto reproducible en esta revisión de fiabilidad. F02,
F03 y F04 tampoco presentan defectos reproducibles. Los skips corresponden a
symlinks, modos POSIX y child watchers en Windows.

F05 a F08 no presentan defectos reproducibles bajo las suites focales de
fiabilidad. F09 a F16 tampoco presentan defectos reproducibles. La siguiente
acción es revisar F17 a F30.

## Hallazgo de estabilidad

La suite agrupada de F30 tuvo un fallo en el caso de heartbeat lento de
QueryFlux al ejecutar varias baterías pesadas en paralelo. El mismo caso pasó
cinco veces en aislamiento. El fallo coincide con contención del host y con
un timeout de limpieza Docker antes de la ejecución del proveedor. Se clasifica
como flake ambiental diagnosticado, no como corrección de producto, y se
mantiene como riesgo para ejecutar lanes de timing de forma secuencial.
