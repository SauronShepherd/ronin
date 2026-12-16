# Supply chain e identidad del candidato

- Commit de artefactos: `41225cc0d`
- Wheel y sdist generados y hasheados mediante `tools.artifact_identity`
- CycloneDX release SBOM: generado y verificado contra `requirements-dev.lock`
- Provenance in-toto/SLSA local: generado y ligado a la identidad del candidato
- `supply_chain_evidence.py`: **PASS**
- Trivy `0.68.1` sobre imagen construida desde el checkout: **0 vulnerabilidades, 0 secretos**
- Evidencia externa: `C:\Users\angel.alvarez\AppData\Local\Temp\ronin-artifacts-41225cc0d-20261216`

La provenance es evidencia local no firmada; no se presenta como builder confiable ni como aprobación externa.
