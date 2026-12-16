# Remediación de superficies de migración

Se ejecutó la batería canónica de las cinco superficies que presentaban atribución desplazada en la matriz:

```text
pytest -q tests/test_migration_studio_api.py tests/test_migration_studio_runtime.py tests/test_fabric_translation.py tests/test_databricks_translation.py tests/test_foundry_translation.py tests/test_dataiku_translation.py
36 passed in 4.63s
```

Este resultado demuestra que las superficies existen y pasan sus pruebas actuales, pero no corrige por sí solo las 50 filas históricas de I01–I10 × F18–F22. Esas filas deben regenerarse con su función canónica, comando específico, SHA y log individual antes de cerrar el gate semántico.
