# Piloto de pruebas Web de Gannar en Railway

El piloto usa una reserva persistente en PostgreSQL y una sola VM activa de pruebas en el proyecto de MIRA. Cada intento arranca desde una imagen de disco preparada una vez. Al acabar se conserva la imagen y se retira la VM. El entorno se obtiene de «RAILWAY_ENVIRONMENT_ID» en el servicio. El revisor y su cola mantienen sus propios procesos. La acción manual [Run tests de CodeBuild](gannar-pr-tests.md) sigue disponible por separado.

## Preparación

1. Publicar en la rama protegida «dev» de Gannar el workflow reutilizable «.github/workflows/mira-web.yml», el controlador «scripts/ci/mira-web.mjs», el ejecutor «scripts/ci/run-quality-job.mjs» y sus pruebas. El workflow que lo invoca se incorpora después, porque GitHub resuelve la referencia «@dev» al validar el archivo llamador.
2. Configurar el [grupo de runners de la organización](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access) «mira-web». Aceptar únicamente el repositorio privado «sport-enlace-sas/gannar-monorepo» y el workflow «sport-enlace-sas/gannar-monorepo/.github/workflows/mira-web.yml@refs/heads/dev». No habilitar el grupo predeterminado.
3. Verificar que la instalación GitHub App de MIRA tenga lectura de Actions y PR para Gannar. El servicio necesita «DATABASE_URL», un token de proyecto Railway del mismo entorno en «MIRA_WEB_RAILWAY_TOKEN» y exactamente una fuente de autorización para registrar runners. La opción «MIRA_WEB_RUNNER_APP=1» permite usar la instalación de la app con tokens de corta duración si la organización le concedió gestión de runners autohospedados. Como alternativa se admite una credencial dedicada en «MIRA_WEB_RUNNER_TOKEN». La identidad elegida necesita escritura para runners autohospedados y lectura del grupo. Guardar las credenciales solo en el servicio MIRA. El piloto se mantiene desconectado si faltan variables o si se configuran las dos fuentes.
4. Preparar y verificar la imagen de disco como se describe abajo. Configurar en MIRA la revisión `id@createdAt` de Railway en `MIRA_WEB_CHECKPOINT_REVISION`. Desplegar el servicio cuando esté autorizado. El supervisor inicializa «mira_web_ci» y toma un bloqueo de PostgreSQL. La ruta «POST /github/ci/web» usa exclusivamente el [OIDC de GitHub](https://docs.github.com/en/actions/reference/security/oidc) con audiencia «mira-web-ci». La cookie del panel no participa. MIRA contrasta el intento contra la API, exige la política y la planificación correctas y comprueba el merge vigente de un PR interno listo hacia «dev».
5. Publicar el cambio del workflow «pr-quality-gate.yml» de Gannar con «MIRA_WEB_CI=github» hasta que el controlador esté en la rama protegida. Seleccionar «railway» para exigir sus resultados en un PR Web interno listo. Verificar SHA, inventario, errores, controles, coste y retirada del runner. Para comparar ambas plataformas, usar «both».

## Imagen sin credenciales

La [imagen guardada de Railway](https://docs.railway.com/sandboxes#checkpoints) contiene el archivo del runner, Node, ICU, Zstandard y las dependencias instaladas con pnpm. Cada restauración obtiene un disco independiente. No capturar nunca una máquina que haya recibido código de PR, credenciales o datos de un trabajo. Una máquina en espera también consume memoria. Destruir la de preparación y cada copia de trabajo.

1. Verificar que la cola está vacía y que no existen runners ni otras VM activas. Crear una única máquina temporal aislada en el entorno del revisor sin importar variables. El procedimiento de preparación usa 8 vCPU y 8 GB. Confirmar el coste disponible antes de repetirlo.
2. Partir de una copia verificada de `mira-web-v1-b5f5feed07c4`, creada con [prepare-web-checkpoint.sh](prepare-web-checkpoint.sh) y el lockfile protegido. Si se prepara desde cero, incluir también el [hook](restore-web-cache.sh). El paso intermedio aún no es una imagen lista para registrar un runner.
3. Generar los dos archivos del ejemplo en un checkout limpio de la revisión protegida de Gannar. Revisar que los manifiestos y `.npmrc` carezcan de credenciales. Transferir únicamente esos dos archivos, [prepare-web-modules.sh](prepare-web-modules.sh) y [restore-web-cache.sh](restore-web-cache.sh) a un directorio privado de la máquina. Ejecutar `bash prepare-web-modules.sh` como root. La receta verifica ambas huellas antes de instalar sin red ni scripts con [pnpm](https://pnpm.io/cli/install#--offline). La instalación usa la ruta definitiva de los comandos generados. Solo se conservan las dependencias y la lista de huellas. Retirar el directorio temporal antes de guardar la imagen.

   ```bash
   test "$(git rev-parse HEAD)" = a78de9adff03e2a74919293a13b1062c23a70698
   git ls-files -z -- .npmrc .pnpmbuiltdeps pnpm-lock.yaml pnpm-workspace.yaml package.json 'apps/*/*/package.json' 'packages/*/package.json' |
     xargs -0 git archive --format=tar --output=../inputs.tar HEAD --
   git ls-files -z -- .npmrc .pnpmbuiltdeps pnpm-lock.yaml pnpm-workspace.yaml package.json 'apps/*/*/package.json' 'packages/*/package.json' |
     LC_ALL=C sort -z | xargs -0 sha256sum > ../inputs.sha256
   ```

4. Guardar la imagen con `railway sandbox checkpoint create mira-web-v2-9c1297bcf6be --id "$VM" -p "$PROJECT" -e "$ENVIRONMENT" --json` solo si la preparación terminó bien. Confirmar que el nombre está libre antes de capturar. Copiar el valor exacto `id@createdAt` de la respuesta a `MIRA_WEB_CHECKPOINT_REVISION`, incluida la fecha UTC con milisegundos. Un nombre reutilizado puede conservar el ID. Destruir la máquina de preparación por su ID incluso si se produjo un error. Verificar que no queda ninguna activa.
5. El supervisor contrasta nombre, ID, fecha de creación y entorno antes y después de restaurar y comprueba el estado del disco antes de pedir una configuración de registro de un solo uso. Si falta la variable, solo se recuperan trabajos activos sin admitir ni reservar trabajos nuevos. Si falta la imagen o se ha sustituido, el trabajo falla sin entregar las credenciales. Una creación incierta conserva el bloqueo de seguridad.
6. GitHub limpia los temporales antes de empezar. El [hook de inicio de trabajo](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts) mueve la caché preparada a la carpeta temporal de ese intento. Gannar verifica los manifiestos de la base protegida antes de reutilizar los módulos. Si cambiaron, instala de nuevo con lockfile congelado. Las comprobaciones de cobertura se conservan en ambos casos. Si cambia el lockfile, pnpm puede descargar paquetes adicionales. Para actualizar la imagen, revisar las nuevas dependencias y sus huellas, usar un nombre nuevo en la receta y en el supervisor y volver a comprobar el arranque. Nunca sobrescribir una imagen en uso.

## Supervisión manual de costes y capacidad

La [cola de Web](../src/mira/web_ci/queue.py) admite PR y reintentos sin límite monetario acumulado. El operador supervisa el [consumo del proyecto en Railway](https://railway.com/project/c5802843-e739-4ae6-a3fa-a2303e8d3c6c/settings/usage?environmentId=79327261-12e1-40cb-814d-579f766669de). Para detener nuevas asignaciones en Railway, cambiar `MIRA_WEB_CI` a `github` en [las variables de Gannar](https://github.com/sport-enlace-sas/gannar-monorepo/settings/variables/actions). El cambio se aplica a las nuevas ejecuciones.

Las reservas previas y la asignación histórica de preparación de US$8,50 se conservan como referencia. Los nuevos intentos reservan la máquina sin apartar dinero. Los reenvíos del mismo intento conservan su identidad y estado. Si se necesita repetir un intento anterior rechazado por saldo, iniciar una ejecución completa sobre la revisión vigente.

Cada lote usa una sola máquina de hasta 24 vCPU y 24 GB, el [máximo estándar de Pro](https://docs.railway.com/sandboxes#sandbox-size). A plena carga, 30 minutos suponen aproximadamente US$1 de cómputo según las [tarifas de Sandbox](https://docs.railway.com/sandboxes#pricing). El supervisor limita la ejecución, vigila el tráfico enviado por la interfaz y detiene el runner al alcanzar 1 GB observado. La VM tiene un plazo de inactividad de dos minutos. Los controles del espacio de trabajo de Railway abarcan otros servicios y siguen siendo independientes.

### Lectura y conciliación

Al iniciar el supervisor, la migración agrega campos opcionales a `mira_web_ci` y crea `mira_web_ci_costs`. No reconstruye tiempos ni importes históricos. Los registros de MIRA muestran los siguientes datos.

- `runner=done` y `runner=failed` describen el cierre de la máquina. `web_conclusion` procede del trabajo Web completado en GitHub para ese intento, SHA y runner. Un dato ausente queda desconocido.
- `sandbox_seconds` mide desde `createdAt` de Railway hasta que MIRA confirma la retirada. Incluye la demora de confirmación. `estimated_cents` supone minutos completos a plena carga y 1 GB de salida. Con supervisión manual se registra como estimación, sin limitar la ejecución siguiente.
- `reserved_cents` conserva las reservas históricas y vale cero en intentos nuevos. `held_cents` incluye solo retenciones históricas pendientes. `actual_cents` suma los cargos brutos conciliados, redondeados al centavo superior por máquina. Sin cargos confirmados se muestra `None`. La salida de conciliación devuelve `null` en `cap_cents` y `remaining_cents`.

La consulta de uso del proyecto devuelve métricas agregadas sin identificador de máquina verificable. Dejar el cargo sin conciliar si falta evidencia individual del coste bruto antes de créditos o descuentos. Evitar repartir la factura del proyecto por duración o por número de intentos.

Solo un operador autorizado que haya verificado el importe y la referencia única del cargo en Railway puede conciliar. En el entorno protegido de MIRA, con las mismas variables del servicio, revisar primero la vista previa.

```bash
python -m mira.web_ci.reconcile --run-id "$RUN_ID" --attempt "$ATTEMPT" \
  --sandbox "$VM" --gross-usd "$GROSS_USD" --evidence "$BILLING_LINE_ID" --operator "$OPERATOR"
```

La consulta confirma que Railway registra la VM como destruida en el entorno correcto. El operador verifica el importe por separado y aporta una referencia sin secretos. La vista previa muestra el histórico y el importe propuesto. Únicamente con autorización para registrar el cargo, repetir con `--apply`. Cada cargo se guarda una vez con su identificador, operador y fecha. Una reserva activa, una creación incierta, una discrepancia o una referencia repetida impiden la operación. La conciliación conserva la reserva original para auditoría y contabiliza también los sobrecostes.

## Operación

- El grupo se valida antes de aprovisionar. Si hay otra VM activa, MIRA se abstiene de crear una. Tras reservar una VM, espera a que el runner de un trabajo aparezca en línea. Cada intento habilita únicamente su propia etiqueta. MIRA comprueba que la reserva en GitHub siga en curso o haya terminado correctamente en ese intento. Si se pierde la reserva, detiene el runner y destruye la máquina aunque otras suites sigan activas.
- El controlador y el ejecutor de pruebas se cargan de la base protegida. Las cuatro particiones de Web comparten una copia limpia de la revisión, una instalación y una compilación de dependencias. El controlador limita Vitest a tres procesos por partición y doce en total. Cada partición tiene su propio directorio personal, temporales e informes. Se ejecutan con el mismo usuario sin privilegios que el runner. Limitar el piloto a cambios internos de confianza. La VM está aislada de los servicios privados, con acceso saliente a internet.
- La preparación instala Zstandard e ICU una vez, antes de capturar el disco. La caché de paquetes se limita al sistema y la arquitectura del trabajo, con una clave específica de las dependencias. La salida de red al guardar la caché cuenta para el límite de 1 GB. No guardar directorios personales, informes ni cachés de tests.
- Si no se conoce el resultado de una creación, conservar la reserva y cotejar inventario, hora e identificadores con Railway antes de liberarla. Nunca destruir una máquina sin confirmar a quién pertenece. El estado «done» informa del cierre del runner. GitHub decide el resultado mediante los informes.
- Si se pierde el runner con el trabajo en cola, volver a «github», comprobar el SHA vigente y usar la reejecución completa autorizada. No cancelar las suites de GitHub automáticamente para liberar el piloto. El selector no altera ejecuciones ya en curso.
- Comprobar al cierre que no quede ninguna VM del piloto ni un runner registrado. Antes de ampliar el alcance, medir la espera, los minutos de control de GitHub, el gasto real en Railway, el tiempo de extremo a extremo y el impacto sobre el revisor.

### Reservas tras esperar en GitHub

Con [la cola de concurrencia](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency), el estado global puede seguir en `pending` al empezar el trabajo de reserva. MIRA vuelve a consultar el intento si el propio trabajo de reserva todavía está en cola. Solo lo admite cuando está en ejecución o terminó bien y coinciden el intento, la revisión, la política, el plan y el PR. Una cancelación o un cambio real de revisión invalida la solicitud. Para investigar `superseded`, buscar la etiqueta del runner y `rejected reason=` en MIRA y contrastar con los trabajos de ese intento en GitHub.
