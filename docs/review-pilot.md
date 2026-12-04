# Piloto A/B del auditor

La cohorte privada contiene 30 revisiones, 15 de Gannar y 15 de seis repositorios de Commizzion. Cada caso fija base, head y los consumidores pertinentes. El control Gannar #1326 conserva dos defectos de comportamiento y tres brechas de pruebas respaldados por respuestas humanas. Los hilos de bot de Commizzion #174 son referencias pendientes de adjudicación.

## Preparar la fuente

Con Python y las dependencias de MIRA más Git y una sesión autenticada de `gh`:

```sh
python scripts/run_review_pilot.py freeze --mirrors /tmp/mira-mirrors --fetch
python scripts/bundle_review_pilot.py --mirrors /tmp/mira-mirrors --output /tmp/mira-pilot.tar.gz
```

El paquete privado incluye `cohort.json` con los merge bases verificados y `mirrors/` con los objetos de los SHAs fijados. El exportador compara los 30 diffs y sus inventarios con los espejos originales. Empaqueta árboles, objetos modificados y archivos de contexto de los SHAs elegidos. Los repositorios exportados son bare y carecen de remotos y credenciales.

OCR requiere encontrar el merge base con Git. Los paquetes nuevos incluyen los commits necesarios entre el merge base y cada head. Para un paquete anterior, prepara `--ocr-ancestry-only` desde los espejos originales y extrae ese suplemento en la misma carpeta de los inputs. Conserva así las fronteras shallow y el contenido congelado sin traer más archivos.

Transfiere el paquete y su `.sha256` por un canal privado autorizado. En el contenedor, usa un directorio dedicado y valida antes de extraer:

```sh
umask 077
install -d -m 700 /tmp/mira-pilot
sha256sum -c mira-pilot.tar.gz.sha256
tar --extract --gzip --file=mira-pilot.tar.gz --directory=/tmp/mira-pilot
```

## Ejecutar o reanudar

Usa el mismo paquete, binario de OCR, configuración y flujo de IA en las dos variantes. Conserva el código de cada variante en una ruta separada. El coordinador ejecuta cada pareja en serie, con 15 casos comenzando por baseline y 15 por candidato. La secuencia es estable al reanudar.

```sh
PILOT=/tmp/mira-pilot
RUNNER=/tmp/mira-pilot-code/scripts/run_review_pilot.py
python "$RUNNER" --cohort "$PILOT/cohort.json" paired \
  --mirrors "$PILOT/mirrors" --config /app/deploy/inlaze-advisory.yaml \
  --output "$PILOT/results" --environment-label railway-mira-pilot \
  --baseline-src /tmp/mira-baseline/src --baseline-revision "$BASELINE_SHA" \
  --candidate-src /tmp/mira-candidate/src --candidate-revision "$CANDIDATE_SHA" \
  --shared-broker
```

Agrega `--plan-only` para consultar el orden sin conectar la sesión o `--pr 1326 --pr 174` para correr los controles. Repite el comando para completar el resto de la cohorte. Cada resultado se escribe de forma atómica. Repetir el comando salta resultados existentes. Usa `--retry-incomplete` para repetir una ejecución fallida con la misma revisión y configuración.

El preflight comprueba el cableado de cada variante sin inferencias. Muestra la ruta de código, la huella de configuración, el acceso al almacén, el orden efectivo de los modelos y el estado de la cola:

```sh
PYTHONPATH=/tmp/mira-baseline/src python "$RUNNER" --cohort "$PILOT/cohort.json" preflight \
  --config /app/deploy/inlaze-advisory.yaml --shared-broker
```

Cambia el valor de `PYTHONPATH` para verificar el candidato. Debe mostrar `adaptive_audit_supported: true`. El modo `replay` permite ejecutar un brazo directamente con `--version baseline|candidate` y `--app-revision SHA`.

`ocr-preview` ejecuta la preparación, la vista previa y el plan de reglas corporativo, sin inferencia. Corre la misma consulta con cada `PYTHONPATH` para comprobar las versiones y huellas del plan antes de iniciar el piloto:

```sh
PYTHONPATH=/tmp/mira-baseline/src python "$RUNNER" --cohort "$PILOT/cohort.json" ocr-preview \
  --config /app/deploy/inlaze-advisory.yaml --mirrors "$PILOT/mirrors" --pr 1326
```

El perfil del piloto incluye las huellas del binario, las reglas y el contrato del checkout. Al incorporar OCR a un diagnóstico existente, usa otro directorio de resultados y una etiqueta de entorno nueva. El puntaje requiere que el plan efectivo de OCR coincida en ambos brazos.

`--shared-broker` requiere ejecutarse en el servicio Railway con el almacén gestionado existente. Si hay un trabajo listo para iniciar, el piloto cede un intervalo de sondeo antes de adquirir el lock PostgreSQL nativo. El límite de espera del modelo gobierna la adquisición y deja que la revisión continúe mientras haya capacidad, incluso con trabajos preparando sus entradas. Los pendientes diferidos aparecen en el preflight. Los bloqueos reales de cuota suspenden con código 75 y dejan el motivo en `suspensions/`; el horario de reintento solo aparece cuando el proveedor o el broker lo registra. El mismo comando vuelve a usar los tramos técnicos ya procesados y retoma el informe narrativo pendiente.

Trabajos, índices, resultados, comentarios simulados y telemetría del piloto viven en archivos privados fuera de la cola de producción. Usa `--managed-state /ruta/sesion-aislada.sqlite` cuando exista un almacén de prueba gestionado. La comparación sigue usando la revisión de seguridad y excluye los datos volátiles de OSV y la detección de PR abiertos.

Cada variante conserva en `attempts/` los intentos por revisión de MIRA, perfil y SHA del PR. El tiempo al check técnico se mide desde el primer ingreso hasta el primer check efectivo. El reporte también muestra la duración integral, el tiempo activo, las pausas entre intentos y el tiempo cedido a producción. El total de tokens suma cada intento, incluidas las narrativas y las suspensiones. Una inferencia sin consumo comprobable impide aprobar la puerta. El historial de cola usa el ingreso y el inicio del primer intento del mismo SHA cuando quedaron registrados. Para el control #174, ambos brazos acreditan los tres consumidores a sus SHAs fijados y el candidato debe identificar al menos un uso real en cada uno.

## Adjudicar a ciegas

```sh
python "$RUNNER" --cohort "$PILOT/cohort.json" blind --output "$PILOT/results"
python "$RUNNER" --cohort "$PILOT/cohort.json" score --output "$PILOT/results" \
  --adjudication "$PILOT/adjudicated.json"
```

Entrega al evaluador `blind-review.md` con las observaciones numeradas, `blind-context.private.json` con las referencias por caso y `adjudication.template.json` para registrar sus veredictos. Guarda `blind-key.private.json` con el operador hasta que el evaluador termine. La clave vincula el identificador aleatorio de cada revisión con su variante.

El evaluador copia `adjudication.template.json` a `adjudicated.json`, confirma los hallazgos independientes del diff con su evidencia y clasifica cada observación por causa raíz. Una observación sin coincidencia registra `addresses_finding: null` y el motivo. Los duplicados remiten al índice anterior. Los hallazgos confirmados por hilos conservan sus `human_reply_ids`. El evaluador registra su identificador y marca la revisión completa al terminar el caso. Un caso puede quedar sin hallazgos con adjudicación explícita.

`score.json` conserva mediana y p90, cobertura por inventario, calidad por causa raíz y las puertas de publicación. Para aprobar necesita las 30 parejas comparables, reducciones de al menos 30% en la mediana de tiempo técnico y tokens totales, cobertura de todos los archivos elegibles, todos los graves confirmados detectados y precisión y recall al menos iguales al baseline. La publicación y la activación quedan bajo control del operador.

## Reversión después de la activación

La opción de despliegue `MIRA_ADAPTIVE_AUDIT` arranca desactivada. Al admitir la primera versión adaptativa, la cola pasa a identificar una revisión por repositorio, PR, base y head. Para pausar el piloto después de ese punto, usa esta versión compatible con la opción desactivada y conserva las filas históricas. Antes de volver a desplegar un binario anterior a esta migración, hay que reconciliar la clave de unicidad que ese binario usa al encolar.

## Piloto con PR entrantes

El despliegue lee `MIRA_LIVE_TRIAL_ID` y la lista explícita `MIRA_LIVE_TRIAL_REPOS`, separada por comas. En producción se mantiene `MIRA_ADAPTIVE_AUDIT=false` como política general. La primera instancia sana con el ID registra la apertura y el cierre de admisión 48 horas después en la base compartida. Reiniciar con el mismo ID conserva el plazo. Los PR con revisiones anteriores a la apertura continúan con su política original.

Cada nuevo PR elegible se asigna bajo un bloqueo transaccional. El número de PR de ambos grupos difiere como máximo en uno. Si están empatados se equilibra el repositorio y se sortea en caso de otro empate. Todos los pushes y reintentos del PR usan la misma variante. Los dos workers pueden atender ambas variantes. V1 ejecuta el flujo clásico y V2 el adaptativo en la misma imagen. El piloto congelado compara adicionalmente las dos revisiones de código exactas.

Al cumplirse el plazo cesa la incorporación de PR nuevos. Los ya inscritos conservan su variante. Advisory Jobs muestra el brazo en cada card y el desplegable **Comparación V1 y V2**. La exportación administrativa `/api/review-trial?trial_id=<id>` incluye los PR y SHA admitidos en la ventana, fallos y cancelaciones, tiempos de espera, worker, revisión del despliegue y tokens incluidos los informes. Los resultados sin medición quedan identificados. Los umbrales de adopción y la adjudicación humana siguen el protocolo de la cohorte congelada.
