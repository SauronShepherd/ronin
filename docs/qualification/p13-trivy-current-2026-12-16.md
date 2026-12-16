# P13 — Trivy actual del checkout

Se construyó la imagen `ronin:p13-scan-20261216` desde el Dockerfile del checkout y se escaneó con `aquasec/trivy:0.68.1` usando `--scanners vuln,secret`.

```text
trivy_exit=0
vulnerabilities=0
secrets=0
```

La imagen se eliminó después del escaneo. El JSON completo se conservó fuera del checkout en `C:\Users\angel.alvarez\AppData\Local\Temp\ronin-trivy-p13-20261216.json`. Esto cierra la limitación local de Trivy, pero no afirma cualificación de canales privados, proveedores hosted o Docker Scout.
