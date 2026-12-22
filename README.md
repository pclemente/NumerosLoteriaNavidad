# NumerosLoteriaNavidad

API JSON estática para consultar los premios de la Lotería de Navidad y de la
Lotería del Niño. GitHub Pages, configurado con origen **GitHub Actions**,
publica el contenido de `output/` en
`https://api-loteria.pabloclementeperez.com/output/`.

## Temporada preparada

La configuración activa está fijada de forma explícita para estos sorteos:

| Sorteo | Año esperado | Inicio (Europe/Madrid) | Datos previos a los primeros premios |
| --- | ---: | --- | --- |
| Navidad | 2026 | `2026-12-22T09:00:00+01:00` | Lista vacía de 2026, estado 0 |
| El Niño | 2027 | `2027-01-06T12:00:00+01:00` | El Niño 2026 |

Antes del sorteo de Navidad los cuatro ficheros de 2026 están en estado
`0`. El listado solo contiene `status` y `year`, y los trece premios del
resumen están pendientes. El histórico de Navidad 2025 se conserva en Git.
El Niño mantiene sus datos de 2026 y anuncia 2027 en `CurrentStatus`.

Los resultados se publican a partir de la hora prevista, cuando RTVE
declara el año esperado y ofrece datos válidos. En Navidad se publican
las primeras pedreas aunque no haya salido ningún premio mayor. En ese caso
los 13 campos del resumen siguen a `-1` y los únicos premios posibles son
pedreas de 1.000 € por serie (100 € por décimo).

Los endpoints estables son:

- `LoteriaNavidad.json`, `LoteriaNavidadResumen.json` y
  `LoteriaNavidadStatus.json`.
- `LoteriaNavidadCurrentStatus.json`, estado de Navidad 2026.
- `LoteriaElNino.json`, `LoteriaElNinoResumen.json` y
  `LoteriaElNinoStatus.json`.
- `LoteriaElNinoCurrentStatus.json`, estado de El Niño 2027.

Los clientes deben consultar `CurrentStatus` para saber si el sorteo de la
temporada configurada ha comenzado. Los `Status.json` heredados pertenecen al
mismo histórico que sus ficheros de números y resumen, por lo que pueden seguir
en estado `4` mientras `CurrentStatus` anuncia el siguiente sorteo con estado
`0`.

Cada fichero generado cuando llegan resultados de la nueva temporada incluye
`year`. En ese momento, los cuatro años, los cuatro estados y el año de
`timestamp` deben coincidir. Se conserva la forma de los campos históricos para
los clientes existentes: todos los valores del listado de números siguen
siendo cadenas, incluido `year`; en resumen, estado y `CurrentStatus`, `year`
es un entero.

## Publicación automática

El workflow `publish-results.yml` consulta RTVE cada cinco minutos desde la hora
de inicio en las ventanas del 22 de diciembre y del 6 de enero. En cualquier
otro día termina sin tocar los datos. También admite publicación manual una vez
alcanzada la hora del sorteo; para inspeccionar sin publicar se usa `stage`.
Tras un cambio validado, el mismo job hace commit y despliega un artefacto Pages
limpio; así no depende de que un push hecho por `GITHUB_TOKEN` active otro
workflow. `deploy-pages.yml` publica los cambios manuales enviados a `main`.
Ambos artefactos conservan `CNAME` y la ruta `/output/`.

Tras cada despliegue se comprueban las cuatro URL públicas del sorteo por
HTTPS, el acceso desde el origen de la web (CORS) y el contenido exacto de
los JSON. Si no hay premios nuevos y la API refleja `main`, el flujo omite el
commit y el despliegue. Si faltaba publicar un commit anterior, se puede
volver a desplegar sin duplicarlo.

La publicación falla sin modificar `output/` si ocurre cualquiera de estos
casos:

- el título o el contenedor `viewLoteriaAAAA` no corresponde al año esperado;
- falta o se repite alguna de las 20 páginas, hay números fuera de su tramo,
  falla HTTPS o no se reconoce la estructura del sorteo en el HTML;
- no hay premios válidos o el detalle y los premios mayores son incompatibles;
- los metadatos no coinciden entre los cuatro JSON;
- una actualización del mismo año retira o reduce un importe, o cambia un
  número ya publicado en el resumen; los premios acumulados sí pueden aumentar.

Las consultas a RTVE usan HTTPS sin verificar el certificado TLS, por lo que
podrían aceptar datos manipulados por un intermediario. Las comprobaciones de
los endpoints públicos siguen verificando sus certificados.

El productor asigna estado `1` desde el primer premio. En Navidad el paso
automático a `2` exige los 13 premios mayores y los 14 millones de euros por serie. Se
comprueban las aproximaciones, centenas, terminaciones, reintegros y
acumulaciones. Las 1.794 pedreas deben completar el reparto. Estas reglas
sirven para validar los importes publicados por RTVE y nunca para rellenar
números ausentes. Si RTVE reordena los cuartos o quintos, se mantienen las
posiciones ya publicadas. En El Niño el estado `2` requiere el resumen
completo. Se actualiza `CurrentStatus` junto a los otros tres ficheros.
Nunca se asignan automáticamente los estados oficiales `3` o `4`.

Si se confirma el fin del sorteo y RTVE aún incorpora las últimas pedreas,
`python lottery_pipeline.py promote navidad --status 2 --confirm-year 2026`
permite cerrar el directo. Se exigen los 13 premios principales y todas sus
aproximaciones, centenas, terminaciones y reintegros. El resumen indica en
`pendingPedreas` cuántas pedreas faltan. Cada consulta conserva el cierre y
elimina ese campo al completar el reparto. La validación final exige el
total íntegro. Al cerrar Navidad, el archivo de estado de iOS incluye el
mismo `message` que `CurrentStatus`.

Si RTVE retira o reduce un premio, `update` conserva la publicación anterior
y deja una copia para revisión en `.lottery-staging/navidad-2026-review/`.
Las rectificaciones revisadas llevan `correctedAt` (hora Unix en segundos) y
`prizeTotal` (euros por serie) en el resumen para que la web pueda reconocerlas.

Cuando ya hay 13 premios principales, el script indica el importe por serie
y la cantidad que falta hasta los 14 millones. También avisa si hay filas
con importes que no se han podido interpretar. Los enlaces a PDF de la
temporada sirven para la revisión manual y no cambian el estado.
Si los datos validados no han cambiado, tampoco actualiza el timestamp ni crea
un commit. El workflow añade exclusivamente los cuatro JSON del sorteo
seleccionado.

GitHub puede desactivar los workflows programados de repositorios públicos tras
60 días sin actividad. `season-readiness.yml` ejecuta las pruebas el 30 de
noviembre de 2026 y registra una sola evidencia de campaña en
`.github/season-readiness.json`; ese commit evita que el calendario llegue
inactivo al sorteo. Si ese preflight falla o no aparece, hay que reactivar
Actions y ejecutarlo manualmente antes del 22 de diciembre. No toca `output/`
ni publica resultados.

## Comprobación manual y runbook

Crear el entorno e instalar dependencias:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Durante el sorteo, basta con ejecutar `python NumerosLoteriaNavidad.py`.
Los lanzadores de números, resumen y estado de Navidad ejecutan la misma
actualización completa de los cuatro JSON en `output/`. El resultado indica
cuántos números y premios mayores hay. Para desplegarlos hay que subir los
cambios a `main`.

Para revisar los resultados antes de escribir en `output/`, usa `stage`.

```bash
python lottery_pipeline.py stage navidad --destination .lottery-staging/navidad-2026
python lottery_pipeline.py validate navidad \
  --directory .lottery-staging/navidad-2026 --expected-year 2026
```

Antes de la hora del sorteo o antes de que RTVE cambie a 2026, el primer
comando debe fallar por fecha o por año de origen. Esa comprobación impide
mezclar sorteos o anticipar premios.

Tras revisar los cuatro JSON, una publicación local exige confirmar el año:

```bash
python lottery_pipeline.py publish navidad \
  --candidate .lottery-staging/navidad-2026 \
  --output output --confirm-year 2026
git diff -- output/LoteriaNavidad.json \
  output/LoteriaNavidadResumen.json output/LoteriaNavidadStatus.json \
  output/LoteriaNavidadCurrentStatus.json
```

Para El Niño se usan `nino` y `2027`. `update` combina las fases anteriores y
es el comando que ejecuta GitHub Actions:

```bash
python lottery_pipeline.py update navidad --confirm-year 2026
python lottery_pipeline.py update nino --confirm-year 2027
```

Para comprobar qué reciben los clientes, con la copia local sincronizada con
`main`, se puede ejecutar antes, durante o después del sorteo

```bash
python lottery_pipeline.py verify-public navidad --attempts 4
```

La publicación de Navidad del 22 de diciembre de 2026 usa el estado `4` para que
iOS muestre los premios como definitivos. Se cotejaron las 1.807 extracciones
publicadas en las [tablas de SELAE](https://www.loteriasyapuestas.es/es/loteria-nacional/tablas-y-alambres.provisional)
con el [listado de El Mundo](https://e00-loterias.uecdn.es/navidad.json).
Los 14.006 números premiados suman 14 millones de euros por serie. Al publicar,
las tablas aún se identificaban como provisionales. La comprobación con el PDF
oficial es independiente. Las versiones anteriores de iOS muestran «Lista
oficial» para cualquier estado `4`.

Para repetir la comparación se puede guardar el HTML de las tablas de SELAE
del mismo sorteo. Esta comprobación es de solo lectura. Detecta también los
cambios de pedrea entre dos números que mantienen el total repartido.

```bash
python lottery_pipeline.py validate navidad --directory output --expected-year 2026 \
  --strict-final --draw-tables /ruta/a/tablas.html
```

Cuando exista lista oficial, primero se contrasta con ella. La promoción exige
resumen completo, cobertura por terminaciones, mínimo de números y fondo total
esperado. El estado `4` además requiere una confirmación explícita:

```bash
python lottery_pipeline.py promote navidad \
  --status 4 --confirm-year 2026 --officially-verified
python lottery_pipeline.py validate navidad \
  --directory output --expected-year 2026 --strict-final
```

Estos comandos solo modifican la copia local. Hay que revisar el diff antes de
hacer commit y push. No se deben copiar resultados de otro año ni publicar
ceros o `-1` como si fueran resultados futuros.

El listado heredado de El Niño 2026 omitía el primer
premio `06703` aunque el resumen sí lo contenía. Se reparó únicamente la clave
canónica `"6703": "2000000"`, contrastada con RTVE y con la
[lista oficial de SELAE del 6 de enero de 2026](https://www.loteriasyapuestas.es/f/loterias/documentos/Loter%C3%ADa%20Nacional/listas%20de%20premios/SM_LISTAOFICIAL.A2026.S002.pdf); el
listado vuelve a sumar los 14 millones oficiales por serie y supera la
validación final. La ruta nueva reconoce las filas especiales `p1` con cero
inicial y exige el importe mínimo del premio mayor. Navidad 2025 permanece sin
cambios: su listado histórico suma 13.999.000 euros y no se promocionará ni se
usará como fuente futura sin contrastarlo antes con la lista oficial.

## Estados

`CurrentStatus` expone `year`, `status`, `state`, `message`, `drawDate`,
`timezone` y `error`. Sus transiciones son:

| `status` | `state` | `message` |
| ---: | --- | --- |
| `0` | `not_started` | `El sorteo aún no ha comenzado.` |
| `1` | `in_progress` | `El sorteo está en curso.` |
| `2` | `completed_pending_verification` | `El sorteo ha finalizado.` |
| `3` | `official_list_available` | `La lista oficial del sorteo está disponible.` |
| `4` | `results_cross_checked` | `Sorteo finalizado. Premios contrastados con las extracciones de SELAE.` |
| `4` | `officially_verified` | `Los resultados del sorteo se han verificado con la lista oficial.` |

`drawDate` y `timezone` permanecen fijos durante toda la temporada. El estado
`3` indica que existe lista oficial en PDF. En `4`, el campo `state` distingue
la comprobación con las extracciones de la verificación con la lista oficial.
El resumen contiene `verificationMethod: "draw_tables"` y `sourceUrl` en el primer caso.

El endpoint es un fichero estático y cambia al publicar resultados validados,
no por el mero paso del reloj. Si `drawDate` ya ha pasado y todavía devuelve
estado `0`, el cliente debe mostrar que la actualización está pendiente en vez
de asegurar que el sorteo no ha comenzado.

Para preparar otra temporada hay que cambiar los años, fechas y horas de
`NAVIDAD` y `NINO` en `lottery_pipeline.py`, los años del selector del workflow
y sus pruebas. Los cron pueden permanecer iguales si se conservan las horas,
porque `scheduled-draw` solo activa las fechas configuradas.
