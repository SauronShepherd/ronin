# Snapshot final de gates GO — 2026-12-16

## Gates reproducibles en el checkout actual

| Gate | Resultado |
|---|---|
| Matriz estructural | 300/300 pares únicos, completa |
| Atribución semántica | 0 sospechas |
| Artefactos de evidencia | 0 ausencias |
| Superficies cambiadas | 588 archivos clasificados, código 0 |
| Regresión completa | 4915 passed, 92 skips, 0 fallos |
| Docker live | 27/27, 15/15 journey estricto |
| Helm + Kind + SQLite | PASS |
| Helm + Kind + PostgreSQL | PASS, recuperación tras reinicio |
| Licencias | PASS, 56/56 distribuciones bloqueadas y decisiones conservadoras registradas |
| P13 supply chain | PASS local: Trivy 0.68.1, 0 vulnerabilidades y 0 secretos; `pip-audit` sin vulnerabilidades conocidas |
| P11 backpressure | PASS a 16.384 registros, cap/resume/reset/replay, 13/13 eventos y 0 errores; presupuesto 600 s |

## Veredicto

La evidencia técnica local es reproducible y está preservada. Los bloqueos de licencia, supply-chain y backpressure que figuraban en snapshots anteriores están resueltos en el checkout actual. El GO definitivo aún requiere cerrar la promoción de release y cualquier gate externo que el contrato Public v1 mantenga separado de la cualificación local; no se reatribuyen históricos ni se declara publicación.
