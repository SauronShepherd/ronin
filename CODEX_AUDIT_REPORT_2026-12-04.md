# Auditoría crítica de Ronin — informe para Codex

**Fecha:** 2026-12-04 (Europe/Madrid)  
**Repositorio auditado:** `C:\Users\angel.alvarez\Documents\ChatGPT\ronin\.build-plan-implementation`  
**Snapshot de cierre observado:** `7596a1928d0f40e42b54b4564795e7d112a0646a`  
**Rama:** `main`  
**Resultado:** **NO-GO técnico** hasta cerrar los bloqueos P0/P1 de seguridad, colección y cualificación.

## 1. Veredicto ejecutivo

El proyecto tiene una base técnica fuerte: el código está bien estructurado, los gates estáticos principales pasan, la arquitectura tiene pruebas negativas, el contrato OpenAPI y las superficies web se validan, y existe evidencia local reciente de Docker, PostgreSQL, proveedores emulados, Helm y backpressure.

Sin embargo, la conclusión no puede ser “listo”:

- El estado público documentado sigue siendo `1/13` familias cualificadas, `0/10` gates de release, `release_ready=false`, `P11=in_progress`, `P13=blocked` y **NO-GO**.
- Hay una lectura de archivos potencialmente arbitrarios sin autenticación en `WorkspaceProjectHTTPServer`.
- La colección de pruebas no es hermética: en el entorno actual falla por colisión con un paquete instalado llamado `tests`.
- Una corrida completa produjo **4.697 pasadas, 90 skips y 14 fallos en 542,71 s**; los 14 fallos se concentran en creación de repositorios Git temporales y los módulos afectados pasan aisladamente. Eso es una señal de dependencia del orden/entorno que invalida una lectura ingenua de “suite verde”.
- El benchmark HTTP bajo contención superó el presupuesto de p95 de lectura (`33,393 ms` frente a `<30 ms`) aunque la repetición aislada pasó. El presupuesto no debe relajarse sin explicar la cola.
- La E2E web por defecto arranca un servidor estático; por tanto, gran parte de los 182 casos publicados no prueba el backend real, autenticación, persistencia ni los contratos de negocio.
- La documentación tiene varias fuentes que se presentan como autoridad pero están atrasadas o mezclan evidencia de candidatos distintos.

No se modificó código de producto. Este archivo es el único entregable de la auditoría; los commits de cualificación que aparecieron durante la revisión se conservaron.

## 2. Alcance y método

Se revisaron 7.040 archivos rastreados: 959 Python, 2.945 Markdown, 2.923 JSON, JavaScript/MJS, SQL, CSS, YAML, scripts de operación, Docker, paquetes, documentación de producto, qualification receipts y pruebas.

Se hicieron pasadas separadas sobre:

1. Inventario, configuración de paquetes, arquitectura y documentación normativa.
2. Seguridad del servidor, autenticación, rutas de archivos, Git, SSRF, secretos y contenedores.
3. Persistencia, DuckDB/Parquet, PostgreSQL, streaming y proveedores.
4. Frontend, accesibilidad, rutas, E2E, servidor estático y rendimiento web.
5. Suite Python, colección, pruebas de integración, pruebas de rendimiento y empaquetado.
6. Consistencia de status ledgers, recibos, SHA de candidatos y runbooks.
7. Revisión independiente de backend, web/tests y documentación por agentes de menor capacidad, seguida de una segunda pasada contra el HEAD que avanzó durante la auditoría.

No se declara el criterio formal de “diez pasadas limpias”: las pasadas encontraron problemas reales, la suite larga no fue estable y el HEAD siguió avanzando. El siguiente agente debe congelar un SHA y repetir los gates antes de cerrar cualquier finding.

## 3. Evidencia ejecutada

### Gates que pasan

| Área | Comando / evidencia | Resultado |
|---|---|---|
| Formato | `ruff format --check python tests tools packages docker` | 956 archivos ya formateados |
| Lint | `ruff check python tests tools packages docker` | OK |
| Tipos | `python -m mypy python tools packages/pyronin/src docker` | 453 archivos, sin errores |
| Sintaxis | `python -m compileall -q python tools packages docker tests` | OK |
| Paquete | `python -m build --wheel --no-isolation --outdir .tmp-audit-wheel` | Wheel construido |
| OpenAPI | `python -m tools.openapi_snapshot` | Snapshot SHA `ef705fb99b2e9a898aa1f73165bbac8abb005b1e854be238e2c0e426de0eaf01` |
| Superficie | `python -m tools.studio_surface` | 129/242 operaciones publicadas coincidentes |
| Web estática | `python -m tools.studio_web_audit` | 72 archivos, 39 módulos, 184 invocaciones, 0 fallos |
| Presupuesto web | `python -m tools.studio_budget --check` | 2.171.102 bytes, 71 assets, 37 módulos JS, 15 CSS |
| Node unit | `node --test web/js/*.test.mjs` | 2/2; con warnings ESM |
| Skills | `python -m studio_cli.entrypoint skills validate --json` | 3/3 válidas |
| Dependencias | `python -m tools.dependency_surfaces` | OK |
| Status generado | `python tools/generate_public_v1_status.py --check` | OK |

Los gates de arquitectura y sus pruebas negativas también rechazan las violaciones deliberadas. En una invocación agrupada quedó sin ejecutar un comando con sintaxis de variable POSIX (`PYTHONPATH=python`) porque el host es PowerShell; el agente siguiente debe ejecutar cada gate con la sintaxis nativa del host y registrar la salida por separado.

### Suite Python

- `pytest --collect-only -q` en una primera medición: 4.798 tests recogidos en 155,80 s.
- Corrida completa sin `tests/perf`: **4.697 passed, 90 skipped, 14 failed, 542,71 s**.
- Los 14 fallos fueron:
  - 3 variantes de `test_remote_sync_policy_loads_exact_notebook_snapshot`.
  - 11 tests de `test_ronin_candidate_boundary.py`.
- Todos fallan al invocar `git init` o `git init --bare` con código 128 dentro de temporales. Los dos módulos pasan cuando se ejecutan aislados; la causa exacta de la interferencia de orden/entorno debe capturarse con stderr de Git.
- En una medición posterior contra el HEAD actualizado, la colección se detuvo en **4.795 tests + 2 errores de colección** por `ModuleNotFoundError: tests.test_ml_foundation` en `tests/test_ml_candidate_hardening.py` y `tests/test_ml_end_to_end_registry.py`.

### Web/E2E

- `npm --prefix web-tests test -- --list`: 182 casos en 31 archivos.
- Pasadas focalizadas reportadas: 65 casos de accesibilidad/teclado/responsive/rutas/errores y 27 journeys de Studio.
- No se ejecutó una suite completa estable de backend/live; los tests por defecto usan el servidor estático y aceptan 404 para `/v1/*` en determinados casos.
- Una corrida de `npm --prefix web-tests test -- --workers=2` falló antes de ejecutar por colisión del puerto fijo 8099.

### Rendimiento

- `python -m pytest tests/perf -q`: 4 tests pasaron y falló el test HTTP de contención.
- Medición del fallo: POST p95 `30,917 ms` con presupuesto `<100 ms`; GET p95 `33,393 ms` con presupuesto `<30 ms`.
- Repetición aislada del test: **1 passed en 6,51 s**. Esto clasifica el problema como sensibilidad a contención/ruido o cola intermitente hasta tener una repetición estadística, no como permiso para subir el límite.

### Evidencia de cualificación existente

`docs/product/public-v1-status.json` registra D2809 como 27/27 tests de integración Docker reales y 15/15 v0.1 estrictos, además de D2808/D2807/D2806. Esta auditoría no volvió a ejecutar esas lanes de Docker; se revisó el contrato, el SHA, la coherencia de los documentos y los resultados publicados. La evidencia está explícitamente acotada y el propio status no la promueve a release.

## 4. Hallazgos críticos y prioritarios

### P0/P1 — bloquear antes de afirmar release o exposición

#### AUD-SEC-001 — Lectura de archivos de Studio sin autenticación

**Evidencia:** `python/studio_server/control_plane.py:1300-1323` resuelve cualquier archivo regular bajo `studio_root`, lo lee completo y lo devuelve. `python/studio_server/control_plane.py:1448-1454` llama a `_serve_studio()` antes de `_authenticate()`.

**Reproducción independiente:** una petición sin token a `/studio/secret.txt` sobre `WorkspaceProjectHTTPServer` devolvió `200` y el contenido `TOP-SECRET`.

**Impacto:** cualquier backup, configuración, fuente o asset legible bajo el root configurado puede quedar expuesto. Además, `read_bytes()` permite consumir memoria con archivos grandes.

**Corrección:** autenticar antes de servir archivos privados, o separar un allowlist explícito de assets públicos con extensión, tamaño máximo y raíz dedicada. Añadir una regresión contra `WorkspaceProjectHTTPServer`; `tests/test_studio_static.py` cubre otra clase (`RoninHTTPServer`) y no protege este camino.

#### AUD-TEST-001 — La colección depende del paquete externo `tests`

**Evidencia:** `tests/test_ml_candidate_hardening.py:23` y `tests/test_ml_end_to_end_registry.py:22` hacen `from tests.test_ml_foundation import _stores`. El repositorio no tiene `tests/__init__.py`, mientras el entorno contiene `C:\Users\angel.alvarez\AppData\Roaming\Python\Python313\site-packages\tests\__init__.py`. La colección falla con `ModuleNotFoundError`.

**Impacto:** una instalación limpia o un entorno con otro paquete `tests` puede excluir dos módulos completos antes de ejecutar ningún caso. El resultado aparente de cobertura y los conteos de tests dejan de ser confiables.

**Corrección recomendada:** convertir `tests` en paquete explícito con `tests/__init__.py`, o eliminar imports entre tests moviendo `_stores` a un helper de soporte no ambiguo. Añadir un smoke test de colección en un entorno con un paquete externo llamado `tests`.

#### AUD-TEST-002 — Fallos de Git sólo en la suite completa

**Evidencia:** la corrida completa produjo 14 fallos en `tests/test_worker_preparation.py` y `tests/test_ronin_candidate_boundary.py`, todos en `git init`/`git init --bare` con código 128. Los mismos casos pasaron aislados. Los helpers locales de esos archivos (`_git`) heredan el entorno sin limpiar las variables `GIT_*`; otros tests como `tests/test_git_source.py` sí tienen un limpiador explícito.

**Impacto:** el resultado cambia con el orden, la configuración Git inyectada por el host o la coexistencia con otras ejecuciones. También dificulta paralelizar la suite de forma segura.

**Corrección:** capturar y mostrar stderr de Git; centralizar un `clean_git_environment()` para todos los helpers; aislar `HOME`/config global y temporales por proceso; añadir una prueba de repetición con `pytest --randomly-seed` y otra con dos workers. No marcar estos 14 casos como “flaky” sin identificar el código 128.

#### AUD-PERF-001 — Presupuesto GET HTTP incumplido bajo contención

**Evidencia:** `tests/perf/test_http_contention_budgets.py:33-36` fija GET p95 `<30 ms`; el test secuencial con un worker de store bloqueado (`:106-177`) midió `33,393 ms`.

**Corrección:** repetir al menos 3–5 veces en host sin otras ejecuciones, registrar mediana/p95/p99/max y separar tiempo de handler, store y scheduler. Si se reproduce, corregir la cola o la contención; si sólo aparece bajo carga externa, documentar la carga del host y convertir el benchmark en una prueba estadística con warm-up y rango aceptable. El presupuesto no debe relajarse como primera acción.

#### AUD-DOC-001 — Política de vulnerabilidades contradictoria

**Evidencia:** `SECURITY.md:13-18` dice que no existe un endpoint privado verificado y `:23-25` ordena no inventarlo. En cambio, `README.md:134` afirma que `SECURITY.md` contiene la ruta privada y `.github/ISSUE_TEMPLATE/bug.yml:9` dirige a una acción privada de vulnerabilidad.

**Corrección:** elegir una sola política verificable. Hasta que exista el canal, eliminar la afirmación de ruta privada del README y de la plantilla; si se habilita, probar el enlace/acción desde una cuenta sin privilegios y registrar el owner y SLA.

### P1/P2 — Seguridad y fiabilidad de producción

#### AUD-SEC-002 — Slowloris: no hay timeout de cabeceras

`WorkspaceProjectHTTPServer` usa `ThreadingHTTPServer` (`control_plane.py:923-926`) y no establece timeout de socket en `setup` (`:1025-1036`). El timeout de `_read_json` (`:1281-1287`) sólo aplica después de recibir las cabeceras. Una conexión que envía una cabecera parcial mantiene el hilo vivo más allá del `request_timeout_seconds` configurado.

Aplicar timeout de lectura de cabeceras, límites de conexiones activas y una prueba con cliente que envía bytes parciales y verifica liberación del hilo.

#### AUD-SEC-003 — SSRF condicional en destinos configurables

`python/studio_server/openlineage_http.py:24-61` valida HTTPS y rechaza redirects, pero no protege resolución DNS a IP privada ni rebinding. `python/studio_cloud/backends.py:95-106` y `:161-175` tienen superficies HTTP configurables similares. Si un actor no confiable controla el destino, existe riesgo de acceso a red interna; si sólo lo controla un operador confiable, la prioridad baja pero la frontera debe quedar explícita.

Reutilizar la política más estricta de `studio_observability/webhook.py:37-89`, resolver y validar cada conexión, bloquear loopback/link-local/private/reserved y añadir pruebas de DNS/rebinding/redirección.

#### AUD-DATA-001 — Colisión case-insensitive de relaciones Parquet

`python/studio_sql/duckdb_engine.py:521-552` compara `relation in current` distinguiendo mayúsculas, aunque DuckDB trata identificadores sin sensibilidad de caso. `events.parquet` y `EVENTS.parquet` pueden reemplazarse silenciosamente.

Normalizar con `casefold()`, fallar con diagnóstico de colisión y añadir un test en Windows/Linux que compruebe que nunca se pierde una relación.

#### AUD-OPS-001 — Imagen mutable y contraseña por defecto en Compose

`compose.yaml:42-51` usa `postgres:16.4-alpine` sin digest y `POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-ronin}`.

Fijar digest verificado, exigir un secreto no vacío fuera de modo explícitamente local, impedir el valor por defecto en perfiles de producción y añadir un gate de configuración que falle cerrado.

#### AUD-OPS-002 — Limpieza de contenedores sin verificación

`python/studio_runners/container.py:450-461` ejecuta `docker rm -f` sin comprobar retorno, reintentar ni verificar desaparición. Los tests sólo comprueban que se invoca el comando (`tests/test_container_kernel_executor.py:281-302`).

Comprobar retorno, inspeccionar el recurso después, reintentar con límite y emitir evidencia de cleanup; añadir tests de error, timeout y recurso huérfano.

### P2 — Web y pruebas automáticas

#### AUD-WEB-001 — La E2E principal no prueba el backend

`web-tests/playwright.config.mjs:56-63` arranca `python static_server.py`; `web-tests/tests/route-traversal.spec.mjs:27-34` permite 404 de `/v1/*` para el origen estático. La mayoría de los 182 casos valida HTML/JS y navegación, no persistencia, autenticación, autorización, stores ni workers reales.

Separar suites con nombres explícitos: `static-smoke`, `real-server-contract`, `docker-live`. El gate de release debe exigir al menos una lane contra wheel instalado y servidor real, además de la lane estática.

#### AUD-WEB-002 — Accesibilidad incompleta en estados interactivos

`web/index.html:73-81` define un `<dialog>` sin `aria-labelledby="confirm-title"`. `web/js/command-palette.js:48` no completa el patrón combobox (`role`, `aria-expanded`, activo en el input), y `:87` coloca `aria-activedescendant` en el listbox en vez del elemento enfocado.

Abrir cada diálogo/paleta en Playwright y ejecutar Axe sobre el estado abierto, además de comprobar foco, Escape, lector de pantalla y navegación por flechas.

#### AUD-WEB-003 — Suite web sin cobertura de JS, snapshots ni matriz de navegador

`web-tests/package.json` no define cobertura V8/Istanbul ni visual regression. `playwright.config.mjs:55` sólo usa Chromium Desktop; los defaults tienen retries 0, trace/screenshot/video desactivados (`:35-53`).

Añadir cobertura de módulos críticos con umbrales, snapshots de rutas/journeys sensibles y una matriz mínima Chromium + Firefox/WebKit o perfiles mobile/touch. Mantener retries bajos, pero conservar trace/screenshot en el primer fallo.

#### AUD-WEB-004 — Puerto fijo y servidor estático ruidoso

`web-tests/static_server.py` fija `127.0.0.1:8099`; dos ejecuciones paralelas chocan antes de empezar. El handler no silencia `FileNotFoundError`, `BrokenPipeError` o `ConnectionAbortedError` de clientes que abortan.

Usar puerto 0 o un puerto asignado por worker, propagar la URL a Playwright y manejar excepciones de cierre como eventos esperables. La ejecución reproducida falló con “port/url already used”.

#### AUD-WEB-005 — Código muerto/duplicado con benchmark sintético

`web/js/app.js:125-126` contiene handlers superpuestos para `migration-optimize`; uno hace POST con `durations_ms:[10,9,11]`, `fingerprint:'cockpit-demo-runtime'` y flags de éxito. El listener de captura posterior (`:126`) llama a `stopImmediatePropagation()`, por lo que no se ha demostrado una promoción activa de ese benchmark; sí hay código muerto/fragil y una ruta sintética peligrosa.

Eliminar el handler duplicado y el benchmark hardcodeado. Añadir una prueba que al abrir el formulario no haga POST y que al confirmar haga exactamente un POST con evidencia real.

#### AUD-TEST-003 — La colección y el arranque son el cuello de botella

La recogida de 4.798 casos tardó 155,80 s y la ejecución no-performance tardó 542,71 s. Hay módulos de integración y fixtures pesados mezclados con unit tests, sin una política visible de selección por capas ni timeout por test.

Medir tiempos de colección por módulo, reducir imports de nivel superior, separar unit/contract/integration/live, añadir `pytest-timeout` por clase de prueba y publicar un timing artifact. Usar sharding sólo después de hacer hermética la suite; paralelizar una suite ambientalmente inestable oculta la causa.

### P2/P3 — Documentación, estado y configuración

#### AUD-DOC-002 — Varias fuentes normativas compiten

`docs/product/RONIN_MASTER_BUILD_TEST_PLAN.md:3-15` sigue fechado 2026-11-14, SHA `c563d...`, 0/13 y 0/10, pero se presenta como documento único. `docs/product/ronin-daily-progress.json` está actualizado al 2026-11-21 y `RONIN_DAILY_BUILD_TEST_PLAN.md:221-222` lo presenta como ledger único. `docs/product/public-v1-status.json` contiene el estado actual y evidencia D2809.

Elegir un único documento generado como autoridad, guardar los demás como históricos explícitos, o validar automáticamente que cada ledger declara `historical`, `candidate_sha`, `generated_at` y `supersedes`.

#### AUD-DOC-003 — El status mezcla candidato y repository HEAD

El JSON registra `observed_main_sha=9f33a8d...` y D2809 asociado a ese candidato, mientras el repository HEAD observado después es `7596a192...` (el commit que registra D2809). Esto puede ser correcto por diseño de evidencia candidate-bound, pero el nombre `observed_main_sha` induce a leerlo como HEAD actual. Además, el mismo JSON conserva el bloque `candidate-identity` con D100 y la `local_verification` con SHA `633980dd`.

Separar `repository_head_sha`, `qualified_candidate_sha`, `evidence_observed_at` y `superseded_evidence`; añadir una validación semántica que marque bloqueadores antiguos como históricos y detecte un SHA no descendiente o no explicado.

#### AUD-DOC-004 — Runbook de release incompleto frente a Public v1

`docs/RELEASE_RUNBOOK.md:3,13-22` describe principalmente v0.1 y 15 pasos. `docs/README.md:129-133` admite que faltan runbooks de migración, web, data/ML, scheduler, seguridad y despliegue. El status actual ya contiene 13 familias y gates adicionales.

Generar un runbook Public v1 con matriz requisito → comando → artefacto → owner → criterio de stop, incluyendo la lane real de backend y la revisión manual de licencias/claims.

#### AUD-DOC-005 — Especificación de Data Engineering sobreafirma estado

`docs/product/DATA_ENGINERRING_STUDIO_FULL_SPECIFICATION_EN.md:3` afirma “Implemented, tested, operationally qualified, and documented”, mientras `:505-510` exige una gate externa y `public-v1-status.json` marca P4 parcial con runtime/CRUD incompletos.

Cambiar el encabezado a estado aspiracional o dividirlo en “implemented”, “qualified” y “planned”; cada afirmación de operación debe enlazar a un receipt candidate-bound.

#### AUD-DOC-006 — Volumen y duplicación dificultan la trazabilidad

Hay aproximadamente 5.665 archivos bajo `docs/qualification`, un `PUBLIC_V1_IMPLEMENTATION_STATUS.md` de miles de líneas, una matriz igualmente grande, JSON diarios y un informe anterior `RONIN_AUDIT_REPORT.md` fechado 2026-09-15. El volumen no es malo por sí mismo, pero varias piezas declaran autoridad y dificultan saber qué sigue vigente.

Introducir un índice generado, retención/archivo por fecha, esquema común de receipt y enlaces desde una única página de estado. Marcar los informes de auditoría anteriores como históricos y enlazar este informe como el más reciente.

#### AUD-CONFIG-001 — Configuración de mutmut obsoleta

`pyproject.toml:310-312` apunta `source_paths=["src"]` y `only_mutate=["src/studio_core/*"]`, pero el código vive bajo `python/`. La campaña de mutación está retirada y documentada en `docs/quality/MUTATION_CAMPAIGN_FINAL.md`, así que no es un fallo de ejecución actual; es configuración muerta que puede dar falsa sensación de cobertura.

Eliminarla o convertirla en una configuración explícitamente archivada que falle con un mensaje claro, y documentar la estrategia de mutation testing vigente.

#### AUD-CONFIG-002 — Warning ESM y coste de arranque Node

Los 2 tests de Node pasan, pero Node emite `MODULE_TYPELESS_PACKAGE_JSON` para `web/js/i18n.js` y `studio-context.js` porque el `package.json` raíz no declara `"type":"module"`.

Declarar el tipo en el package correcto o usar extensión `.mjs` de manera consistente; repetir el smoke test y eliminar el parse/reparse warning.

## 5. Mejoras de rendimiento

### Código de producto

1. Evitar leer archivos completos con `read_bytes()` antes de servirlos: validar tamaño y usar streaming acotado.
2. Instrumentar el camino submit/status con spans o métricas de tiempo para separar HTTP, serialización, store y scheduler; el p95 fallido no permite localizar el cuello de botella.
3. Establecer timeouts de socket y límites de concurrencia en el servidor ThreadingHTTPServer para evitar que conexiones lentas consuman hilos.
4. Precalcular/normalizar índices de relación Parquet y detectar colisiones antes de registrar tablas.
5. Revisar el coste de imports de nivel superior del CLI y módulos de integración; la recogida de tests tarda 155,80 s y es una señal medible de arranque pesado.
6. Convertir las operaciones de cleanup de Docker en operaciones idempotentes verificadas, para no dejar recursos que degraden ejecuciones posteriores.

### Automatización de pruebas

1. Primero hacer determinista la colección: `tests/__init__.py` o helpers sin imports ambiguos; aislar `GIT_*`, temporales y configuración global.
2. Registrar siempre `pytest --collect-only`, duración de colección, versión de Python/Git, `PYTHONPATH`, variables de configuración y SHA.
3. Dividir gates por capas: unit rápida, contract, integration local, PostgreSQL/Docker y live/provider. Cada capa debe declarar qué no cubre.
4. Añadir timeout por test y un reporte de los N más lentos; no usar sólo el tiempo total.
5. Para HTTP, hacer warm-up, varias repeticiones, p50/p95/p99/max y carga controlada; guardar la distribución como artefacto, no sólo el booleano pass/fail.
6. Para Playwright, asignar puertos por worker, usar trace/screenshot al primer fallo, ejecutar una lane contra el servidor real y añadir cobertura/visual snapshots.
7. Evitar reintentos como solución de estabilidad: mantener `retries=0` en local y usar un único retry diagnóstico en CI/local qualification sólo después de almacenar trace y causa.
8. Crear una prueba de “fresh environment”: instalar wheel en una carpeta fuera del checkout, inyectar un paquete externo `tests`, limpiar `GIT_*` y ejecutar colección + smoke.

## 6. Plan accionable para el siguiente agente de Codex

### Fase 0 — Congelar y reproducir

1. Crear un snapshot inmutable de SHA y no mezclar commits de cualificación durante la ejecución.
2. Capturar `git status`, `git rev-parse HEAD`, Python/Node/Git/Docker, `PYTHONPATH`, `GIT_*` y configuración pytest.
3. Reproducir por separado la colisión `tests` y los 14 fallos Git; conservar stderr y comandos exactos.

### Fase 1 — Bloqueos

1. Corregir el orden de autenticación/allowlist de Studio y añadir la regresión sin token.
2. Hacer la colección hermética frente al paquete externo `tests`.
3. Limpiar el entorno Git de todos los helpers y resolver el código 128; repetir la suite completa dos veces con distinto orden.
4. Repetir el benchmark HTTP en host silencioso; perfilar antes de cambiar el presupuesto.

### Fase 2 — Exposición y datos

1. Añadir timeout de cabeceras y límites de conexión.
2. Corregir SSRF condicional y colisiones Parquet.
3. Fijar imagen Postgres por digest y eliminar la contraseña por defecto en perfiles no locales.
4. Verificar cleanup de contenedores con retorno, retry e inspección.

### Fase 3 — Web y contratos

1. Crear lane Playwright contra wheel/servidor real, con URL/puerto dinámico.
2. Corregir diálogo y command palette, probar estados abiertos con Axe/foco/teclado.
3. Eliminar handlers duplicados y benchmark sintético; exigir exactamente una petición real.
4. Añadir cobertura JS, snapshots críticos y al menos un perfil móvil/otro motor.

### Fase 4 — Estado y release

1. Consolidar una fuente de autoridad y marcar ledgers históricos.
2. Separar SHA del repositorio, SHA del candidato cualificado y SHA del receipt.
3. Completar el runbook Public v1 y corregir el sobreclaim de Data Engineering.
4. Ejecutar otra auditoría iterativa sobre el SHA congelado y actualizar este informe sólo con evidencia nueva.

## 7. Criterio de cierre

El informe no debe cerrarse como “resuelto” hasta que:

- la colección sea 0 errores en un entorno limpio con un paquete externo `tests` presente;
- dos corridas completas consecutivas sean reproducibles y expliquen cualquier skip;
- el servidor no sirva archivos privados sin autorización;
- el benchmark HTTP cumpla el presupuesto bajo carga controlada o tenga una excepción explícita justificada;
- exista una E2E real contra backend para cada familia release-critical;
- los ledgers y SHA sean semánticamente consistentes;
- el runbook y las afirmaciones de producto distingan implementado, probado, cualificado y aprobado.

