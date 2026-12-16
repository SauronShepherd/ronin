# Gate de superficies cambiadas

El manifiesto actual contra `origin/main` se generó con:

```text
python -m tools.changed_surface origin/main HEAD
```

Resultado: **588 archivos**, todos clasificados en el esquema `ronin.changed-surface/v1`; código de salida `0`. La superficie `evidence/` queda clasificada como `qualification`.
