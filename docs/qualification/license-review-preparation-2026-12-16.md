# Preparación de revisión de licencias

Se proyectó la política existente contra el inventario exacto vigente con:

```text
python -m tools.license_policy_profile --inventory third_party/licenses-v1.json --source-policy third_party/license-policy-v1.json --output <external-temp> --omit-stale-reviews
```

Resultado: **35 decisiones existentes reutilizables**, **0 decisiones stale omitidas** y **21 decisiones nuevas pendientes**. La herramienta no creó ninguna decisión automática. El gate continúa fallando cerrado hasta que un mantenedor revise los 21 paquetes de [license-review-queue-2026-12-16.md](license-review-queue-2026-12-16.md), incluyendo `allow/deny`, `notice_required`, `attribution_required`, rationale y evidencia exacta.
