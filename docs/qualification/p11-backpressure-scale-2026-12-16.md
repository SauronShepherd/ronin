# P11 — escala de backpressure

Resultados reproducibles del caso `live streaming sustained backpressure drains configured records with reset-safe replay`:

| Carga | Resultado | Tiempo |
|---:|---|---:|
| 1.024 | 1/1 passed, 12 eventos OK | 126.42 s |
| 4.096 | 1/1 passed, 12 eventos OK | 267.17 s |
| 16.384 | falló por `Failed to fetch` al alcanzar 300 s | 365.51 s |

Los tres entornos se limpiaron. Esto demuestra una frontera de rendimiento real: la recuperación y el replay son correctos hasta 4.096 registros en la configuración actual, pero la carga de 16.384 excede el presupuesto de la lane. P11 no debe promoverse como ilimitado hasta optimizar el procesamiento o ampliar y justificar el presupuesto operativo.
