# Piloto de revisiones V1 y V3

La admisión usa un identificador nuevo en `MIRA_LIVE_TRIAL_ID`, un candidato explícito en `MIRA_LIVE_TRIAL_CANDIDATE=v3` y la lista autorizada de `MIRA_LIVE_TRIAL_REPOS`. La política de `deploy/inlaze-advisory.yaml` conserva la cobertura exacta. Los workers 1 a 3 toman versiones vigentes. El 4 da prioridad a las históricas y puede tomar otra vigente cuando no hay históricos listos. Todos usan el mismo flujo administrado. Compara los tiempos de cada variante por despliegue para distinguir el efecto de cambiar la capacidad.

La primera puesta en marcha fija las 48 horas. Un reinicio conserva el inicio, el final y las asignaciones. Cada PR elegible nuevo recibe una sola versión. Se equilibra primero el total y después cada repositorio. Si el número de PR es impar, un grupo tendrá uno más. Al cierre dejan de entrar PR nuevos. Los inscritos conservan su versión en los siguientes pushes. Solo los eventos recibidos dentro de la ventana forman parte de la comparación.

## Lectura de resultados

En Advisory Jobs abre **Comparación del piloto**. El administrador puede consultar `/api/review-trial` o usar `?trial_id=` con el identificador anterior. El detalle incluye repositorio, PR, base, SHA, worker, despliegue, intento, espera, conclusión y consumo.

- El tiempo técnico va desde la recepción hasta el primer check verificado para la misma base y cabeza. El informe completo requiere entrega comprobada. Los informes parciales, históricos privados y versiones sin check se contabilizan aparte.
- El consumo observado incluye intentos de revisión, narración y evaluaciones de hilos atribuibles. La mediana principal usa versiones verificadas con medición completa. Se informa de las mediciones incompletas. Los costes de indexación global sin SHA quedan fuera.
- Cada hallazgo identificado por su comentario original cuenta una vez. Se asocia por repositorio, PR y SHA original. Las bases ambiguas se separan. Se prioriza una evaluación aprobada y después una concluyente. Una evaluación rechazada queda fuera del porcentaje. Una corrección se verifica por separado.
- La precisión provisional usa aciertos divididos entre aciertos más errores en hilos evaluables. La cifra aprobada exige una decisión humana registrada. Los hilos sin respuesta y los casos inconclusos no demuestran acierto. Para medir defectos omitidos hace falta una referencia independiente.
- Antes de promover, comparar también el tamaño de los cambios, el P90, las cancelaciones y el porcentaje con cobertura verificada. El cierre del piloto no promueve al candidato.

Para detener la admisión anticipadamente se puede retirar el identificador del entorno y conservar los datos. Para conservar la versión de PR ya inscritos se debe dejar correr la ventana. Un identificador existente rechaza cambios de candidato o repositorios.
