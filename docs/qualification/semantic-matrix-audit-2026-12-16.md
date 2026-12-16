# Auditoría semántica de la matriz de 300 revisiones

La auditoría estructural confirma 300 pares únicos I01–I10 × F01–F30. La auditoría semántica ejecutada con `python -m tools.iteration_matrix_semantic_audit docs/qualification/iteration-feature-matrix.json` identifica **148 filas sospechosas** porque el comando registrado no contiene el nombre de la superficie canónica de la función. El proceso termina con código 1 de forma intencionada.

Esto no demuestra que esas pruebas sean inútiles. Demuestra que la evidencia actual no permite atribuirlas inequívocamente a la función declarada. Por tanto, el recuento 300/300 no puede convertirse en GO sin remediación.

| Grupo | Sospechosas |
|---|---:|
| F02–F17, salvo F15 | 6 cada una |
| F18–F22 | 10 cada una |
| F25 | 7 |
| F29 | 1 |
| **Total** | **148** |

## Remediación obligatoria

1. Reejecutar cada fila sospechosa con un comando que nombre la superficie canónica o registrar una justificación explícita y una segunda prueba específica.
2. Añadir a cada fila la ruta de log, el SHA ejecutado, el resultado observable y, cuando aplique, la captura visual.
3. Volver a ejecutar la auditoría semántica y la auditoría estructural. El gate solo pasa con cero sospechosas y 300 pares únicos.
4. No marcar una fila como `COMPLETE` solo por herencia de un checkpoint anterior.

Esta auditoría es un detector de atribución, no un sustituto de una prueba funcional.
