# Cualificación final de licencias — 2026-12-16

Con autorización explícita del usuario, se completaron las 21 decisiones que faltaban en `third_party/license-policy-v1.json`. Se eligió una política conservadora:

- `decision: allow` solo para licencias declaradas compatibles con la distribución.
- `notice_required: true` y `attribution_required: true` para las 21 entradas nuevas.
- Cada decisión está ligada al `evidence_sha256` exacto del inventario.
- `packageurl-python` conserva una nota especial porque su wheel no contiene un archivo legal separado.

Resultado reproducible:

```text
python -m tools.license_qualification --inventory third_party/licenses-v1.json --policy third_party/license-policy-v1.json
license qualification: ok (56 locked distributions)

pytest -q tests/test_license_qualification.py tests/test_license_policy_profile.py tests/test_release_evidence.py tests/test_public_v1_status.py
75 passed
```
