# Iteración 28 — progreso

Estado: `COMPLETED_WITH_STABILITY_BLOCKER`

Foco: cualificación live de streaming y análisis de estabilidad bajo secuencias
largas de escenarios Redpanda.

## Verificación

- Studio surface: 131/242.
- Capability status: válido.
- Route consistency: 200 operaciones.
- Regresión global previa: 4.902 passed, 92 skipped, 0 failed.
- Cualificación live aislada del sink Parquet: 1/1 passed.
- Evidencia aislada: `%TEMP%/ronin-live-iter28-parquet-70827359116649958265634cc3829ccc`.
- Cualificación live aislada del supervisor soak: 1/1 passed; 63/63 respuestas
  HTTP 200 y sin errores del servidor.
- Cualificación live aislada del workflow de eventos: 1/1 passed; 12 llamadas
  API correlacionadas y 0 errores.
- Cualificación live aislada de límites near-record/near-batch: 1/1 passed;
  13 llamadas API correlacionadas y 0 errores del servidor.

## Hallazgo

La ejecución agrupada de 14 escenarios streaming obtuvo 7 passed, 3 skipped
y 4 failed. Los cuatro fallos posteriores fueron `Failed to fetch` y el log
registró pérdida de conexión al broker Redpanda, `StreamingRunUnavailable` y
respuestas 503. El mismo caso Parquet pasa aislado con 11 llamadas API, todas
correlacionadas y sin errores.

Interpretación final de esta iteración: los cuatro casos que fallan dentro de
la batería agrupada pasan individualmente en fixtures limpios. La evidencia
apunta a inestabilidad acumulativa del fixture single-broker o de la secuencia
de tests, no a una regresión funcional reproducible de Parquet, supervisor,
workflow o límites de bytes.

## Acciones completadas

1. Repetir los cuatro casos fallidos individualmente: completado; los cuatro
   pasan en aislamiento.
2. Separar el fallo funcional de la disponibilidad del broker: completado;
   los fallos agrupados son `Failed to fetch`, pérdida de conexión y 503.

## Pendiente de la siguiente iteración

1. Ejecutar una secuencia mínima agrupada y medir salud, memoria y reinicios de
   Redpanda para localizar el umbral de inestabilidad.
2. Mejorar el aislamiento/reinicio del fixture o el ciclo de vida de
   consumidores si la causa queda demostrada.
3. Repetir la cualificación agrupada completa y exigir 14/14 antes de retirar
   este bloqueador de estabilidad.
