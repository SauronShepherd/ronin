# Cualificación local de seguridad y ejecución durable

Suites ejecutadas en el checkout actual:

```text
pytest -q tests/test_security_redaction.py tests/test_security_policy.py tests/test_supply_chain_evidence.py tests/test_container_sbom.py tests/test_container_sbom_boundaries.py tests/test_durable_execution.py tests/test_execution_recovery.py
82 passed in 42.88s
```

Este resultado cubre contratos locales de seguridad, SBOM, redacción y recuperación durable. No certifica proveedores externos, secretos gestionados, HA ni aprobación legal.
