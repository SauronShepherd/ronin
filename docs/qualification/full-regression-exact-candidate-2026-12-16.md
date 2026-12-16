# Regresión completa del candidato exacto

- Commit probado: `c568e312850e73984297d6468d885ae25f952c3c`
- Comando: `python -m pytest -q`
- Resultado: **4.916 passed, 92 skipped, 0 failed**
- Duración: `783,81 s`
- Fecha: `2026-12-16`

Los skips corresponden a integraciones opt-in sin endpoint configurado (PostgreSQL, S3/Azure, Trino, OTLP, Spark/SDP), aceptación Docker/live, multi-broker real, symlinks/modos POSIX y capacidades Windows. No hubo errores de colección ni fallos de tests.

Esta ejecución cubre la base de código del candidato; los cambios documentales posteriores no alteran la superficie funcional probada.
