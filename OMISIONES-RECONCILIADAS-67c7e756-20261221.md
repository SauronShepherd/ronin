# Omisiones reconciliadas · checkout `67c7e756`

Fuente: `C:\ANGEL\Personal\Ronin\tests\OMISIONES-67c7e756.md`, cotejada con los nodeids actuales y ejecuciones locales del 2026-12-21. `PASS` siempre significa ejecución directa del nodeid o de la selección exacta declarada por el lanzador. `BLOCKED` no se cuenta como PASS.

## Resultado individual

| Claves | Estado | Evidencia/procedimiento |
|---|---|---|
| S1 | PASS | Docker qualification, 27 casos, incluido `test_docker_container_executor_real`. |
| S2–S6 | PASS | Suite PostgreSQL aislada: DSN local `ronin` y 64 casos PASS. |
| S7 | PASS | `test_real_replicated_kafka_recovers_after_leader_failure`, tres Redpanda brokers, tópico replicado, detención/reinicio del broker líder; `1 passed` en 11.37 s. |
| S8 | PASS | Docker qualification ejecutó worker Docker real. |
| S9–S15 | PASS | `test_postgres_streaming_checkpoint_real.py`, DSN `RONIN_POSTGRES_TEST_DSN`, 7 casos PASS. |
| S16–S19 | PASS | Lanzador Trino real, imagen digest-pinned, 4/4 PASS. |
| S20 | PASS | Docker qualification: backup/restore PostgreSQL + volumen local. |
| S21–S22 | PASS | Docker qualification con Azurite y Floci/S3 reales. |
| S23–S40 | PASS | Suite PostgreSQL aislada, 64 casos PASS. |
| S41 | PASS | ML S3 real contra Floci dentro de Docker qualification. |
| S42 | PASS | POSIX Linux qualification; symlink rejection ejecutado. |
| S43–S44 | BLOCKED / fuera de alcance local | SDP Studio oficial/external requiere `SDP_PROJECT_ID` o `SDP_STUDIO_COMMAND`; no existe sustituto local autorizado ni forma de acreditar el proveedor externo. |
| S45 | PASS | Spark Connect qualification, 1/1 PASS, servidor Apache Spark real. |
| S46–S47 | PASS | POSIX Linux qualification, nodeids de symlink y watcher ejecutados. |
| S48–S53 | PASS | Docker qualification, journey V01 con worker real; 27/27 PASS global. |
| S54 | PASS | OTLP qualification, collector real, 1/1 PASS. |
| S55–S56 | PASS | POSIX Linux qualification, symlink/source/local ingestion, 8/8 PASS. |
| S57–S61 | PASS | Suite PostgreSQL/connector real con DSN explícito; PASS directo. |
| S62–S65 | PASS | POSIX Linux qualification; permisos y symlink ejecutados en Linux. |
| S66–S69 | PASS | Suite PostgreSQL de revisiones/conectores/checkpoints; PASS directo. |
| S70 | PASS | POSIX/Linux y Docker qualification cubren rechazo de artefactos symlinkados. |
| S71–S91 | PASS | Suite PostgreSQL de workflows/scheduler; PASS directo con DSN aislado. |
| S92 | PASS | POSIX Linux qualification; rechazo de symlink en source control. |

## Resumen

- PASS directo: 90.
- PENDING obligatorio: ninguno de los 92 nodeids históricos aplicables localmente.
- BLOCKED por dependencia/proveedor fuera de alcance: S43–S44.
- Omisiones Playwright Live nuevas: ninguna en las campañas de infraestructura; `2/2` PASS en Chromium y móvil, sin skips.
- Las cuatro omisiones Live históricas deben seguir separadas de este inventario: las pruebas Live filtradas actuales no las convierten automáticamente en PASS; se requiere el nodeid y perfil correspondiente.

## Evidencias

- PostgreSQL: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-postgres.xml`.
- Docker + Floci + Azurite + worker: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-docker-20261221\`.
- POSIX/symlink: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-posix-20261221c\qualification.json`.
- OTLP: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-otlp-20261221\qualification.json`.
- Trino: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-trino-20261221\qualification.json`.
- Spark Connect: `C:\Users\angel.alvarez\Documents\ChatGPT\ronin-omissions-spark-20261221\qualification.json`.

## Próxima acción

Mantener S43–S44 como `BLOCKED_EXTERNAL` hasta disponer del CLI/proyecto oficial; no instalar ni inventar un proveedor compatible para convertirlas en PASS.
