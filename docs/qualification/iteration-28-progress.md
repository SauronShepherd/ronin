# Iteración 28 — progreso

Estado: `IN_PROGRESS_WITH_STABILITY_BLOCKER`

Foco: cualificación live de streaming y análisis de estabilidad bajo secuencias
largas de escenarios Redpanda.

## Verificación

- Studio surface: 131/242.
- Capability status: válido.
- Route consistency: 200 operaciones.
- Regresión global previa: 4.902 passed, 92 skipped, 0 failed.
- Cualificación live aislada del sink Parquet: 1/1 passed.
- Evidencia aislada: `%TEMP%/ronin-live-iter28-parquet-70827359116649958265634cc3829ccc`.

## Hallazgo

La ejecución agrupada de 14 escenarios streaming obtuvo 7 passed, 3 skipped
y 4 failed. Los cuatro fallos posteriores fueron `Failed to fetch` y el log
registró pérdida de conexión al broker Redpanda, `StreamingRunUnavailable` y
respuestas 503. El mismo caso Parquet pasa aislado con 11 llamadas API, todas
correlacionadas y sin errores.

Interpretación actual: inestabilidad acumulativa del fixture single-broker o
de la secuencia de tests, pendiente de reproducir y corregir. No se debe
marcar como regresión funcional del sink Parquet todavía.

## Próximas acciones

1. Repetir los cuatro casos fallidos individualmente.
2. Ejecutar una secuencia mínima que reproduzca la caída de Redpanda.
3. Medir memoria, salud y reinicios del contenedor broker.
4. Corregir el fixture o el ciclo de vida de consumidores si la causa queda
   demostrada.
5. Repetir la cualificación agrupada completa.
