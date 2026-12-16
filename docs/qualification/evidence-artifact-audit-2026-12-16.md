# Auditoría de artefactos de evidencia

La auditoría ejecutada con `python -m tools.iteration_matrix_evidence_audit docs/qualification/iteration-feature-matrix.json` encuentra **270 filas sin artefacto recuperable**. Las 30 filas restantes usan claves `checkpoint.*`, que son referencias internas y deben resolverse en el dossier final.

La mayoría de las ausencias son referencias `%TEMP%/ronin-iXX-FYY.log`. El gate termina con código 1. No se acepta una ruta temporal como evidencia final: cada revisión debe conservar un log dentro del repositorio o en el corpus externo preservado, con SHA y resultado verificable.
