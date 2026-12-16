# Límite actual de P13

La política de licencias ya pasa con 56 distribuciones exactas y `pip-audit` sobre `requirements-dev.lock` termina con código 0. El checkout actual no tiene el ejecutable Trivy instalado, y Docker Scout no sustituye una exploración Trivy reproducible.

El checkpoint histórico conserva una observación de 32 findings de Trivy. Esa observación no se reatribuye ni se borra, pero tampoco se considera evidencia actual del checkout. P13 permanece `blocked` hasta ejecutar una exploración de supply chain con herramienta disponible y conservar su manifiesto, o hasta documentar una revisión de seguridad equivalente.
