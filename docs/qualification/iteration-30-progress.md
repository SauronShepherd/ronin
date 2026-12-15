# Iteración 30 — cualificación multi-broker RF3

Estado: `COMPLETED_WITH_EXTERNAL_RELEASE_BLOCKERS`

## Cambio implementado

La cualificación multi-broker reproducía un 503 durante la elección de líder
de Redpanda porque el escenario intentaba reanudar el stream tras solo tres
segundos. La ventana se amplió a seis segundos en los escenarios de failover y
recuperación del backlog. Las aserciones de salud, checkpoint, lag, broker
detenido y recuperación permanecen estrictas.

## Evidencia final

- Fixture de tres brokers Redpanda con factor de replicación 3.
- Failover desde checkpoint durable: pasado.
- Recuperación tras pérdida de quórum: pasado.
- Drenaje de backlog de dos particiones tras reinicio: pasado.
- Resultado conjunto: 3/3 pasados, 0 omitidos, 0 fallos.
- Auditoría live: 48 eventos correlacionados, 0 gaps de autorización y 0
  errores inesperados de servidor o red.
- Errores registrados: 4, todos asociados a interrupciones inducidas y
  clasificados por el auditor como esperados.
- Evidencia: `%TEMP%/ronin-iter30-rf3-final-c9340499793d4784989ef83c1576f4cb`.

## Auditoría de candidatos

- 68 receipts analizados.
- 68 estructuralmente válidos.
- 0 inválidos.
- 0 SHAs sin resolver.
- 50 referencias de evidencia rotas.

Las referencias rotas siguen siendo un bloqueo de evidencia de release. No se
han reescrito ni eliminado receipts históricos. La siguiente acción es
regenerar o recuperar únicamente la evidencia que consuma un gate vigente y
verificarla desde un checkout limpio.

## Estado de release

Este resultado cierra la cobertura local RF3 de streaming multi-broker. No
modifica por sí solo `release_ready`, que continúa dependiendo de los gates de
release, receipts, integraciones externas y aprobaciones humanas pendientes.
