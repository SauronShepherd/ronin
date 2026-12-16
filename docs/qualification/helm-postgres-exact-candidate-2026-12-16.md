# Helm/Kind + PostgreSQL qualification

- Commit probado: `b0fb07274f59c73bdeea4e04fec892bbb768e510`
- Helm: `v4.3.1`
- Backend: PostgreSQL 16 (`postgresql://postgres:ronin@host.docker.internal:55432/ronin`)
- Lint, Secret boundary, install/readiness, health, Studio y API autorizada: **PASS**
- Upgrade y rollback: **PASS**
- Job durable tras reinicio del contenedor PostgreSQL: **PASS**
- Job durable tras reinicio del deployment: **PASS**
- Limpieza del cluster Kind: **PASS**
- Evidencia externa: `C:\Users\angel.alvarez\AppData\Local\Temp\ronin-helm-exact-b0fb07274-postgres-20261216`
