# Regresión completa del checkout

La primera ejecución completa encontró un fallo en `tests/test_changed_surface.py`: los 270 artefactos preservados bajo `evidence/` no estaban clasificados por el manifiesto de superficies. Se corrigió `tools/changed_surface.py` para clasificar `evidence/` como `qualification`.

Resultado inicial:

```text
4914 passed, 92 skipped, 1 failed
```

Tras la corrección, el test fallido y los auditores de cualificación relacionados pasan:

```text
16 passed
```
