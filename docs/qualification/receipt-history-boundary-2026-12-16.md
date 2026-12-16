# Límite de retención del corpus histórico

La auditoría actual del alcance `candidates` inspecciona 68 candidatos: los 68 son JSON válidos y no contienen SHA sin resolver. Persisten 50 referencias a directorios temporales ya inexistentes, todas pertenecientes a evidencia histórica externa.

Esto no se convierte en PASS por omisión ni se corrigen las rutas para reatribuir evidencia. El auditor genera un manifiesto de archivo derivado, pero mantiene el resultado fail-closed (`broken_references=50`). El candidato actual debe usar únicamente artefactos reproducibles y archivados del checkout exact-head.

Comando reproducible:

```powershell
python tools/qualification_receipt_audit.py --scope candidates --json
```

Conclusión: las referencias históricas rotas están clasificadas como deuda de retención, no como fallo del código actual; el gate de release no puede cerrarse usando ese corpus hasta que cada artefacto se regenere o se archive de forma durable.
