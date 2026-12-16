# Contratos de release cualificados

Ejecución local actual:

```text
pytest -q tests/test_release_evidence.py tests/test_verify_release_artifacts.py tests/test_supply_chain_evidence.py tests/test_artifact_identity.py tests/test_artifact_qualification.py
81 passed, 1 skipped in 7.86s
```

El único skip es la prueba de symlinks no disponible en Windows. Estos contratos no sustituyen el bundle de release completo, la revisión de licencias ni las aprobaciones humanas.
