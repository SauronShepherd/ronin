# Regresión completa del checkout

La primera ejecución completa encontró un fallo en `tests/test_changed_surface.py`: los 270 artefactos preservados bajo `evidence/` no estaban clasificados por el manifiesto de superficies. Se corrigió `tools/changed_surface.py` para clasificar `evidence/` como `qualification`.

Resultado inicial:

```text
4914 passed, 92 skipped, 1 failed
```

Tras la corrección, la regresión completa y los auditores de cualificación pasan:

```text
4915 passed, 92 skipped in 494.27s
```

Los skips son lanes explícitamente opt-in o no disponibles en este host, como Docker, PostgreSQL real, proveedores externos y symlinks privilegiados.
