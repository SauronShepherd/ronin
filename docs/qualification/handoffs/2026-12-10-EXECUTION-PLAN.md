# Ronin — plan de implementación, pruebas y gate de release — 2026-12-10

## Objetivo y decisión

Este documento convierte el handoff de D2862 y los informes de auditoría en un
plan ejecutable, registra lo que se ha implementado y separa con precisión la
evidencia local de los gates que dependen de infraestructura o de aprobación
humana. El objetivo es producir un candidato candidate-bound reproducible sin
convertir evidencia histórica incompleta en una aprobación.

La decisión actual es `NO-GO`. No publicar, promover, firmar ni desplegar
hasta cerrar los gates R-01, R-03, R-04, R-05, R-07 y R-08.

## Criterios de cierre

- `GO` exige un único SHA candidato, checkout limpio y todas las lanes
  obligatorias ejecutadas sobre ese mismo SHA.
- Los receipts históricos no se reescriben, rellenan ni inventan. Una
  referencia ausente es evidencia no verificable y mantiene el gate cerrado.
- Los gates live, de proveedores, worker image, PostgreSQL externo, seguridad,
  legales y humanos no se marcan como aprobados sin ejecución o aprobación
  verificable.
- El gate Trivy permanece fail-closed para severidades `UNKNOWN,LOW,MEDIUM,
  HIGH,CRITICAL`; un resultado distinto de cero requiere remediación o una
  decisión de riesgo explícita y firmada.
- Los artefactos generados durante una build no deben escribirse dentro del
  sandbox cuya manifest se usa para congelar el candidato.

## Matriz de trabajo

| ID | Trabajo | Implementación realizada | Prueba de salida | Estado |
|---|---|---|---|---|
| R-01 | Auditoría estricta de receipts | Auditor fail-closed con schema, JSON, referencias y SHA; política de archivo explícita; manifiesto derivado de archivo con clasificación y hashes | `python -m tools.qualification_receipt_audit --archive-manifest ...` y tests dedicados | Rojo por corpus histórico; el manifiesto queda `proposed_pending_maintainer_approval` y no promueve ni valida receipts inválidos |
| R-02 | Limpieza asyncio/Proactor | Subprocesses Docker terminados y esperados en `finally`; reloj determinista para heartbeat | worker runtime con `PytestUnraisableExceptionWarning` como error | Cerrado localmente |
| R-03 | Determinismo web | Configuración explícita: cobertura/snapshots sólo en Chromium; restauración de foco basada en el trigger real del tutorial | matriz larga candidate-bound completa y repetición WebKit 10x | PASS local: `765/765` en 26,8 min sobre Chromium desktop/móvil, Firefox y WebKit; WebKit dirigido `30/30` |
| R-04 | Live frontend↔backend | Preflight fail-closed conservado; no se inventó configuración externa; cualificación local Floci/Terraform completada con cleanup verificado | lane live con API, jobs, token, workspace, Studio, tráfico y PostgreSQL reales | Bloqueado por configuración externa ausente; Floci local no sustituye la cualificación live |
| R-05 | Supply chain y seguridad | Versiones alineadas, ocho paquetes, imágenes runtime/probe, SBOM CycloneDX, provenance local y dos SBOM Trivy bound | identidad, SBOM, provenance, inventario de contenedores y Trivy estricto | Evidencia estructural PASS; gate de vulnerabilidades NO-GO por seis CVE UNKNOWN en cada imagen |
| R-06 | Performance | Receipt candidate-bound generado para `ad95bc55…` | carga HTTP candidate-bound y presupuestos existentes | PASS: 2/2; GET p95 16,155 ms y POST p95 14,795 ms |
| R-07 | Candidato final | Boundary limpio verificado para `ad95bc55…` (7.165 archivos; archive SHA `b83e282f…`; manifest SHA `6a7408f2…`) | checkout limpio, boundary verificado, un SHA y todas las evidencias enlazadas | Identidad PASS; faltan regenerar paquetes, imágenes, SBOM, provenance y qualification para este SHA |
| R-08 | Governance | Checklist y criterios documentados | firmas/decisiones humanas, legales y de riesgo | Pendiente externo |

## Implementación aplicada

1. `tools/qualification_receipt_audit.py` y sus tests validan fail-closed
   schema, JSON, referencias y SHAs. El corpus actual contiene `2927` JSON:
   `98` válidos, `2829` inválidos, `677` legacy sin schema, `1` JSON inválido,
   `1` schema incorrecto y `56` referencias rotas. No se ha reescrito ningún
   receipt histórico.
2. `python/studio_worker/runtime.py` ahora conserva y termina/espera los
   subprocesses de limpieza que hayan quedado vivos después de un timeout.
   Esto elimina la causa reproducible del `ProactorBasePipeTransport` no
   cerrado en el recorrido de worker.
3. `tests/test_worker_runtime.py` usa un reloj monotónico determinista para
   cubrir heartbeat durante ejecución lenta sin depender del wall clock.
4. Se alineó la versión a `0.1.0a0` en `VERSION`, metadatos Python, plugins,
   Helm y README, y se añadió `docs/qualification/VERSION_MATRIX.md` con
   `tools/version_matrix.py` y tests.
5. Se refrescaron los pins del probe Alpine, incluidos `musl`, OpenSSL y
   BusyBox; el contrato Docker quedó en `27` tests.
6. Se añadió `docs/qualification/RECEIPT_ARCHIVE_POLICY.md`; archivar no
   convierte evidencia ausente en evidencia válida.
7. La matriz web candidate-bound quedó cerrada en `765/765`; el presupuesto
   requiere ratificación explícita de `2174867` a `2175267` bytes por los
   cambios de foco del tutorial y compatibilidad de la matriz. `studio_web_audit`
   queda en `72` archivos, `39` módulos y `183` invocaciones, sin fallos.

## Evidencia ejecutada

### Python y calidad estática

- Suite completa previa a esta última congelación: `4769 passed, 90 skipped`.
  La advertencia global de transporte asyncio fue investigada y el recorrido
  específico de worker pasó `17/17` con `PytestUnraisableExceptionWarning`
  tratado como error.
- Suite dirigida de regresión, supply chain, SBOM, versionado, receipts y
  performance: `99 passed`.
- Ruff sobre `python tools tests`: PASS.
- Mypy sobre `python tools`: PASS.
- Qualification aislada del artefacto `pyronin`: `92 passed`.
- Contrato Docker de lock del probe: `27 passed`.

### Web

- Matriz Chromium por defecto: `393/393`.
- Matriz completa inicial: `781/781`.
- Repetición larga documentada con Chromium, móvil, Firefox y WebKit, un
  worker: `780 passed, 1 failed`. El fallo fue timeout Firefox de 60 s en
  `tests/notebook-scheduler-streaming-security.spec.mjs` durante `goto` o
  teardown.
- Repetición aislada del archivo problemático en Firefox, un worker:
  `30/30`; los tres casos se repitieron diez veces. Se obtuvo el mismo PASS
  aislado en la repetición posterior.
- Repetición ampliada del mismo archivo en Chromium desktop, Chromium mobile,
  Firefox y WebKit, diez veces por proyecto y un worker: `120/120` en
  aproximadamente `9.2 min`.
- El resultado aislado no demuestra determinismo bajo la carga de la matriz
  completa; por eso R-03 sigue abierto. No aumentar timeouts, retries ni
  relajar proyectos como sustituto del análisis causal.

### Budget web

El cambio de aislamiento por workspace de Cloud Studio añadió una superficie
medida de `2.174.867` bytes (`71` assets, `37` módulos, `15` stylesheets y
`5.902` bytes HTML). El baseline anterior era `2.174.474`; se ratificó
explícitamente a `2.174.867` después de que las pruebas de seguridad standalone
pasaran `2/2` y el auditor web pasara `72/72` archivos. El gate sigue siendo
fail-closed para cualquier incremento posterior; este ratchet documentado no
autoriza aumentos futuros ni sustituye la matriz web completa.

### Receipts

`python -m tools.qualification_receipt_audit` termina con código no cero por
la invalidez y referencias rotas descritas arriba. En `candidates/` hay `68`
receipts con schema actual y `28` referencias a evidencias históricas ausentes.
La salida debe permanecer fail-closed.

### Performance candidate-bound en `9c5abd45bf73091bd761e3c25a752ac9b5f70ddc`

Receipt externo: `C:/Users/angel.alvarez/AppData/Local/Temp/ronin-performance-9c5abd45.json`.

- POST `/v1/jobs`: `200` muestras, p50 `14.834 ms`, p95 `19.696 ms`, máximo
  `80.394 ms`, presupuesto `<100 ms`, throughput `83.698/s`.
- GET `/v1/jobs/{id}`: `200` muestras, p50 `14.617 ms`, p95 `19.345 ms`, máximo
  `30.821 ms`, presupuesto `<30 ms`, throughput `90.609/s`.

### Supply chain y packaging del candidato `53f3b3a6ff246d0b6861de3b5d472f40c530df1f`

- Ocho artefactos wheel/sdist, todos en `0.1.0a0`.
- Identidad de artefactos con paquetes, `ronin-runtime.tar`,
  `ronin-probe.tar` y los dos SBOM Trivy crudos: `12` subjects.
- SBOM de release CycloneDX `1.6`: generado y verificado contra la identidad.
- Provenance in-toto/SLSA local: generada y validada contra identidad y SHA;
  es evidencia local, autodeclarada y no firmada, y no acredita builder
  confiable ni nivel SLSA.
- `tools.supply_chain_evidence --require-container-inventory`: PASS con dos
  imágenes distintas, Trivy `0.76.1`, `56` paquetes OS en probe y `59` en
  runtime.
- Imágenes construidas y smoke-tested:
  - runtime: `sha256:f666ed4d...90b08a`.
  - probe: `sha256:ffa74eef...d66fe`.
- Trivy estricto (`vuln,secret`, severidades `UNKNOWN` a `CRITICAL`): cada
  imagen contiene las mismas seis vulnerabilidades `UNKNOWN` del Go stdlib
  embebido en Docker CLI `v1.27.4`, todas con corrección disponible en
  `1.27.5` o `1.26.12`; no se detectaron secretos. CVE: `CVE-2026-97044`,
  `97047`, `97048`, `97049`, `97050` y `97053`. El comando termina con código
  `1`, por lo que R-05 permanece bloqueado.
- Boundary final verificado: `7165` archivos, `28,243,233` bytes, archive
  SHA-256 `0c84d122cdad7d3c502a141b8ea00a8df9c8d68c02802e49d9fc3199292278d2`
  y manifest SHA-256
  `d0fb839c713b439709508bbc0fffd8056b8b416c2c55c3ff2b9586e5edb0f5f0`.

### Live

`npm --prefix web-tests run test:live` se detuvo correctamente en el preflight
por ausencia de `RONIN_LIVE_API_URL`, `RONIN_LIVE_JOBS_API_URL`,
`RONIN_LIVE_API_TOKEN`, `RONIN_LIVE_WORKSPACE`, `RONIN_STUDIO_E2E_URL`,
`RONIN_LIVE_API_TRAFFIC_OUTPUT` y `RONIN_LIVE_PG_PORT`. Sin estos valores no
se puede afirmar cualificación frontend↔backend, worker image, proveedores,
PostgreSQL o configuración externa.

La cualificación PostgreSQL real aislada del runner oficial pasó `3/3` en
`tests/integration/test_postgres_connector_checkpoint_real.py` con
`postgres:16.4-alpine` fijado al digest
`5660c2cbfea50c7a9127d17dc4e48543eedd3d7a41a595a2dfa572471e37e64c`.
Evidencia: `C:/Users/angel.alvarez/AppData/Local/Temp/ronin-pg-checkpoint-930`.
Es evidencia candidate-bound de checkpoint/composición y cleanup, no sustituye
la configuración live externa ni demuestra cancelación de sentencia
PostgreSQL end-to-end.

## Plan de ejecución restante

### R-01 — receipts históricos

1. Mantener el auditor y su exit code fail-closed.
2. Obtener del mantenedor la decisión sobre cada familia histórica:
   recuperar evidencia exacta, registrar un manifest de archivo aprobado o
   declarar explícitamente no verificable.
3. No modificar el JSON histórico ni fabricar schemas, SHAs o referencias.
4. El auditor ya puede emitir un manifiesto derivado con hash, tamaño,
   clasificación y motivo por cada JSON. La ejecución actual produjo 2.927
   entradas: 46 candidates válidos, 22 candidates inválidos, 677 legacy sin
   schema, 1 corrupto, 1 schema no soportado, 2.156 históricos no verificables
   y 24 históricos válidos. Su estado es
   `proposed_pending_maintainer_approval`; no cambia el exit code ni convierte
   evidencia inválida en válida.
5. Ejecutar de nuevo el auditor y adjuntar el manifest/decisión; sólo cerrar
   si el alcance candidate-bound requerido queda sin inválidos.

### R-03 — matriz web larga

1. Repetir el archivo problemático y la matriz completa con un `outputDir`
   nuevo, reporter line/JUnit y artefactos de trace conservados.
2. Comparar orden de test, proyecto, worker, puerto del servidor, procesos
   Firefox huérfanos y estado del static server entre ejecución aislada y
   ejecución completa.
3. Si aparece de nuevo, capturar el trace y corregir la causa concreta en
   fixture/servidor/teardown; no ocultarla con más timeout o retry.
4. Exigir una matriz completa verde y una repetición estable antes de cerrar.

### R-04 — live

1. La cualificación local aislada con Floci 2.1.0 y Terraform 1.13.5 pasó
   topology/health, init/validate/plan/apply/refresh/destroy, observación de
   S3/SQS y residual resources vacío; la evidencia queda en el artefacto
   ignorado `.tmp/floci-qualification-9541f427/qualification.json`. Esto no
   cierra el gate live ni sustituye proveedores o servicios reales.
2. Proporcionar configuración externa real y aprobada, incluyendo imagen de
   worker, proveedores, PostgreSQL y ubicación de tráfico.
3. Ejecutar el preflight y después todas las suites live con un worker.
4. Guardar receipts, hashes de imagen/configuración y resultado de autorización.

### R-05 — seguridad y packaging

1. Actualizar o reconstruir el Docker CLI embebido para que Go stdlib sea una
   versión corregida, verificando compatibilidad del probe y runtime.
2. Repetir build, smoke, `docker save`, SBOM Trivy y scan estricto; no aceptar
   una excepción implícita.
3. Mantener la validación estructural de identidad/SBOM/provenance y documentar
   cualquier excepción firmada por seguridad si el CVE no puede remediarse.

### R-06/R-07 — congelación candidate-bound

1. Si cambia el commit después de este documento, crear un sandbox nuevo desde
   el SHA final con `ronin_candidate_boundary`.
2. Construir paquetes desde copias de sus fuentes fuera de ese sandbox para no
   introducir `build/` ni `*.egg-info` en la manifest.
3. Construir/smoke-testear imágenes, incluir TAR y SBOM crudo en la identidad,
   generar SBOM/provenance/bound SBOM y validar todo contra el mismo SHA.
4. Ejecutar performance, artifact qualification, receipts y las gates locales
   desde un checkout limpio; verificar boundary al final.

5. La cancelación PostgreSQL debe probarse extremo a extremo con una sentencia
   bloqueada (`pg_sleep` o equivalente), cancelación ligada al request,
   terminación observable en PostgreSQL, descarte de la conexión no recuperable
   y transición durable del run. Los timeouts de conexión/adquisición y el
   rollback al devolver conexiones no bastan para cerrar este criterio.

### R-08 — governance

Registrar explícitamente la aprobación o rechazo de producto, seguridad,
legal/licencias, protección de datos, operaciones y propietario del riesgo.
Una ausencia no es un PASS.

## Estado actual y criterio final

La implementación local ha cerrado varios defectos reales y ha producido
evidencia reproducible. El primer candidate d5 dejó un sandbox con outputs de
build posteriores a su manifest; ese procedimiento se corrigió y el candidato
`53f3b3a6…` se generó desde un sandbox limpio, construyendo paquetes desde
copias externas y verificando el boundary al final.

El resultado sigue siendo `NO-GO` mientras exista cualquiera de estos hechos:
receipts inválidos o no verificables en el alcance, matriz web larga no
determinista, live no ejecutado, Trivy estricto rojo, boundary no verificado o
aprobaciones humanas/legal/governance ausentes. Este documento no es una
aprobación de release.

## Actualización de ejecución — `b302141f945b33d6016bb0086600bc5809032630`

Esta sección supersede únicamente los resultados operativos obsoletos de las
secciones históricas; no reescribe receipts ni relaja criterios de cierre.

- El checkout actual está limpio y el boundary más reciente fue generado y
  verificado para este SHA: `7165` archivos, `28.253.738` bytes, archive
  SHA-256 `990c895f783f97d728fa375ac1109560f338f7cdccdb91ff24c2d72ad51944bc`
  y manifest SHA-256
  `8dbfefb77418e09e1e63e1e2b3fcb38888f67037615c3f753abc40fa9b39b8a8`.
- La matriz web larga quedó en `765/765` sobre Chromium desktop/móvil,
  Firefox y WebKit, y el caso Firefox repetido aisladamente pasó `30/30`.
  El presupuesto actual (`2.175.267` bytes, `71` assets) y el auditor web
  (`72` archivos, `39` módulos, `183` invocaciones, sin fallos) pasan.
- La auditoría estricta de receipts sigue fail-closed: `2927` analizados,
  `98` válidos, `2829` inválidos y `56` referencias rotas. El manifiesto
  derivado conserva estado propuesto y no valida ni promociona históricos
  inválidos.
- El contrato del runner Docker exige ahora referencias inmutables con formato
  `repository@sha256:<digest>`, coherente con el contrato del appliance. Sus
  `27` tests pasan y una cualificación aislada del appliance pasó `1/1`; la
  imagen del caller se preservó.
- La cualificación Docker completa local anterior pasó `27/27`, pero sus
  imágenes y receipts no se consideran automáticamente candidate-bound a este
  SHA posterior y deben regenerarse en la congelación final.

La decisión continúa siendo `NO-GO`: siguen abiertos el corpus histórico, la
lane live externa, el scan Trivy por seis CVE `UNKNOWN` corregibles, la
regeneración completa de packaging/SBOM/provenance para el SHA final y las
aprobaciones humanas, legales y de governance.

## Actualización de ejecución — `d9fad60eea39b7e18157e2e1afa75b09b492c129`

- La suite Python completa sobre este checkout pasó `4771` tests, con `90`
  skips explícitos y cero fallos.
- Se corrigió el aislamiento de las llamadas Git de `changed_surface` y del
  generador de status Public v1: ambas usan la raíz del repositorio y eliminan
  overrides ambientales `GIT_*`, evitando falsos fallos bajo orden completo de
  pytest. El caso que fallaba en la suite pasó después `10/10` en la prueba
  dirigida y la repetición completa pasó verde.
- Los tres ledgers Public v1 se sincronizaron al SHA actual y
  `python -m tools.generate_public_v1_status --check` pasa.
- Formato, lint y tipos pasan: Ruff dejó `3969` archivos formateados, Ruff
  check sin errores y mypy sin problemas en `452` archivos fuente. El cambio
  de formato de cuatro archivos fue exclusivamente mecánico y sus tests
  dirigidos pasan `32/32`.

Este commit es una evidencia local adicional; no altera el estado `NO-GO` de
los gates externos, históricos, de seguridad o governance indicados arriba.
