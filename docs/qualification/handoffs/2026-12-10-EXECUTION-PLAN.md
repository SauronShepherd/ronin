# Ronin — ejecución de trabajo restante — 2026-12-10

## Objetivo

Cerrar, con evidencia reproducible, los pendientes del handoff de D2862 sin
convertir resultados históricos, diagnósticos o bloqueos externos en un `GO`.
El candidato de partida es `ce6bb7457fff3e5d6c8bdd8a528af63103b4b449`.

## Reglas de cierre

- `GO` requiere un único SHA candidato, checkout limpio y todos los gates
  obligatorios ejecutados sobre ese mismo SHA.
- El corpus histórico no se reescribe ni se inventa. Una evidencia ausente se
  clasifica como no verificable y mantiene el gate cerrado.
- Los gates live, de proveedores, de worker, legales y humanos no se pueden
  marcar como aprobados sin ejecución o aprobación real.
- Todo comando debe registrar resultado, duración, entorno, SHA y artefactos.

## Plan y estado

| ID | Trabajo | Implementación | Prueba de salida | Estado |
|---|---|---|---|---|
| R-01 | Auditoría estricta de receipts | Auditor fail-closed con schema, JSON, referencias y SHA | `python -m tools.qualification_receipt_audit` y tests dedicados | En curso; corpus sigue rojo |
| R-02 | Limpieza asyncio/Proactor | Terminar y esperar subprocesses Docker en `finally` | worker runtime con `-W error::pytest.PytestUnraisableExceptionWarning` | Cerrado localmente |
| R-03 | Determinismo web | Diagnóstico de orden, servidor y teardown; corregir causa raíz si se reproduce | matriz larga, Firefox/WebKit y repetición | Pendiente de matriz larga |
| R-04 | Live frontend↔backend | Validar preflight, worker image, providers, PostgreSQL y configuración externa | lane live con artefactos externos y hashes | Bloqueado por configuración externa |
| R-05 | Supply chain | Generar SBOM/provenance, validar digests, paquetes y versiones | verificadores de artefactos y manifests | En curso |
| R-06 | Performance | Repetir candidato bajo carga con baseline y umbrales existentes | receipt candidate-bound de performance | Pendiente |
| R-07 | Candidato final | Congelar cambios, producir SHA único y checkout limpio | todas las lanes apuntan al mismo SHA | Pendiente |
| R-08 | Governance | Completar checklist humana/legal/seguridad | firmas o decisiones reales | Pendiente externo |

## Orden de ejecución

1. Validar estado y gates locales después de cada modificación.
2. Cerrar R-01 y R-02, porque afectan la confiabilidad de la evidencia y de
   la suite base.
3. Diagnosticar R-03 con ejecuciones reproducibles; no cambiar timeouts ni
   relajar proyectos.
4. Ejecutar R-05 y R-06 en el SHA de trabajo; no reutilizar receipts de otro
   candidato.
5. Preparar R-04 y ejecutar sólo si existen todos los endpoints, proveedores,
   imagen y variables requeridas.
6. Congelar un SHA limpio para R-07 y repetir las lanes obligatorias.
7. Solicitar o registrar R-08; mantener `NO-GO` si falta cualquier aprobación.

## Comandos de verificación local

```text
python -m tools.qualification_receipt_audit
python -m pytest -q
python -m pytest -q -W error::pytest.PytestUnraisableExceptionWarning tests/test_worker_runtime.py
ruff check python tools tests
mypy python tools
python -m tools.generate_release_sbom --help
python -m tools.generate_release_provenance --help
```

## Evidencia observada durante esta ejecución

- Suite Python: `4769 passed, 90 skipped`; una advertencia global quedó
  investigada y el recorrido `test_worker_runtime.py` pasa con warnings como
  errores.
- Firefox aislado: `30/30` con diez repeticiones del archivo problemático.
- Auditor actual: `2927` receipts, `98` válidos, `2829` inválidos, `677`
  legacy sin schema, `1` JSON inválido, `1` schema incorrecto y `56`
  referencias rotas.
- El auditor falla con código distinto de cero cuando existe cualquier
  invalidez, referencia rota o SHA irresoluble.

## Criterio final

El estado seguirá siendo `NO-GO` hasta que R-01, R-03, R-04, R-05, R-06,
R-07 y R-08 tengan evidencia suficiente y candidate-bound. Este documento no
es una aprobación de release.
