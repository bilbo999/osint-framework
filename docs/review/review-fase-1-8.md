# Revisión de solo lectura — Fases 1–8

Fecha: 2026-11-23 · Rama: `fase-03-collectors-workers` · Commit revisado: `43e7593` (Fase 8) · Árbol limpio
(solo se ha creado este archivo; las pruebas auxiliares se ejecutaron en un directorio temporal fuera del repo).

Alcance leído: `CLAUDE.md`, `docs/SPECS.md`, `docs/architecture.md` (ADR-001…022) y `docs/phases/phase-02.md` … `phase-08.md`,
más el código de `backend/app` y `backend/tests` que se cita. **`docs/SPEC.md` y `docs/phases/phase-01.md` no existen**: la
especificación es `docs/SPECS.md` y la Fase 1 no tiene documento propio (sus decisiones viven en los ADR-001…014).

Leyenda de estado: **Verificado** = comprobado leyendo el código (y, cuando se indica, reproducido con un script);
**Sospecha** = deducido del código pero no reproducido, o depende de comportamiento externo no comprobado.

---

## 1. Resumen (10 líneas)

1. Las comprobaciones están en verde: **802 passed, 39 skipped** (pytest), ruff, black y mypy (strict) sin errores.
2. El modelo de provenance (validadores de `Finding`/`Relationship`, `validate_output`) es sólido y la regla 3 se cumple.
3. **Crítico:** el Exposure Score **crece en cada re-escaneo** con el mismo input (reproducido: 16,87 → 28,57 → 36,73).
4. **Crítico:** el borrado "total" deja **datos personales en `graph_outbox`** (emails, nombres) para siempre (reproducido).
5. **Alto:** un email `x@gmail.com` hace pivot a `gmail.com` y la infraestructura de Google puntúa como exposición del objetivo.
6. **Alto:** las reglas de exposure puntúan por tipo de finding sin mirar el sujeto (la organización del hosting cuenta
   como "identidad"; el teléfono que tecleó el usuario cuenta como "contacto expuesto").
7. **Medio:** la entity resolution enlaza `info@example.org` ↔ username `info` sin ningún contexto (score 0,80 ≥ 0,75, reproducido).
8. **Medio:** posible SSRF en `http_technologies` (desactivado por defecto), errores de SQLAlchemy con datos personales en los
   logs, y `DELETE /targets/{id}` que deja findings y evidencias huérfanos que siguen puntuando.
9. Los tests son numerosos y deterministas, pero **no detectan** los dos críticos (uno excluye `graph_outbox` a propósito,
   el otro solo cuenta scores) y la paridad Neo4j/InMemory se salta por defecto.
10. Plan propuesto: 5 lotes de una sesión; empezar por privacidad/borrado (lote 1) y corrección del Exposure (lote 2).

### Resultado de las comprobaciones

| Comando (en `backend/`) | Resultado |
|---|---|
| `uv run pytest -q` | **802 passed, 39 skipped** en 48,7 s (los skips: integración sin `OSINT_TEST_*` y la mitad Neo4j de `test_queries_inmemory.py`) |
| `uv run ruff check .` | All checks passed |
| `uv run black --check .` | 283 files would be left unchanged |
| `uv run mypy` | Success: no issues found in 278 source files |
| Grep de pesos de la Fase 7 (`0\.[0-9]+ *\*\|weights *= *\{` en `app/scoring`) | sin coincidencias |

No se ejecutaron `npm run build`, `pytest -m integration` (sin servicios) ni `uvicorn` (no pedidos).

---

## 2. Tabla de hallazgos (ordenada por severidad)

| ID | Sev. | Archivo:línea | Resumen | Estado | Esf. |
|---|---|---|---|---|---|
| C1 | Crítico | `backend/app/scoring/exposure.py:87`, `:267` | El Exposure suma findings de todas las ejecuciones: re-escanear infla el score | Verificado + reproducido | M |
| C2 | Crítico | `backend/app/repositories/outbox.py:28-34`, `backend/app/services/investigations.py:207` | `graph_outbox` conserva `normalized_value`/`display_name` tras borrar la investigación | Verificado + reproducido | M |
| A1 | Alto | `backend/app/collectors/builtin/email_basics.py:52-68`, `backend/app/services/orchestrator.py:344-370` | Pivot de email a dominios de proveedores genéricos (gmail.com…) | Verificado | S |
| A2 | Alto | `config/scoring.yaml:87-88`, `:96-97`; `backend/app/scoring/exposure.py:148-159` | Reglas sin noción de sujeto: puntúan el hosting como identidad y el input como contacto | Verificado | M |
| M1 | Medio | `backend/app/analyzers/features.py:111-140`, `backend/app/analyzers/entity_resolution.py:146` | ER enlaza email↔username con el mismo handle sin contexto (doble conteo + `source_diversity` mal definida) | Verificado + reproducido | M |
| M2 | Medio | `backend/app/collectors/builtin/http_technologies.py:43-48`, `:100-111`; `backend/app/domain/validation.py:56-63` | SSRF: GET a cualquier IP (127.0.0.1, 169.254.169.254, 10/8…) y redirecciones sin filtrar | Verificado | S |
| M3 | Medio | `backend/app/services/orchestrator.py:226,243,251,314`; `backend/app/db/session.py:28-37` | `detail=str(exc)` loguea errores de SQLAlchemy con los parámetros (datos personales) | Verificado + reproducido | S |
| M4 | Medio | `backend/app/models/finding.py:24`; `backend/app/services/investigations.py:123-137` | `DELETE /targets/{id}` deja findings/evidencias (`target_id` → NULL) que siguen puntuando | Verificado | M |
| M5 | Medio | `backend/app/services/investigations.py:26,251-252`; `backend/app/workers/settings.py:122` | Una investigación queda `RUNNING` para siempre si el worker muere (409 en cada re-escaneo) | Verificado (lectura) | M |
| M6 | Medio | `backend/app/services/correlation.py:157,180` vs `backend/app/scoring/confidence.py:248-256` | La correlación deja de ser idempotente tras la Fase 7: reescribe todo y encola outbox en cada ejecución | Verificado (lectura) | S |
| M7 | Medio | `config/scoring.yaml:80-81`, `:94-95` | `identity.person_name` y `contact.email` solo los emite `seed_pivot` (excluido): nunca puntúan | Verificado | S |
| M8 | Medio | `backend/app/api/v1/investigations.py:89-97` | Se puede borrar una investigación `RUNNING`: el worker sigue consultando fuentes externas | Verificado (lectura) | S |
| T1 | Medio | `backend/tests/unit/services/test_investigations.py:246` | El test de "0 filas residuales" excluye `graph_outbox` a propósito (oculta C2) | Verificado | S |
| T2 | Medio | `backend/tests/unit/services/test_scoring_pipeline.py:447-455` | El test de re-ejecución solo cuenta scores, no comprueba que el total se mantenga (oculta C1) | Verificado | S |
| T3 | Medio | `backend/tests/unit/graph/test_queries_inmemory.py` (13 skips) | La "misma semántica que Neo4j" solo se prueba con `OSINT_TEST_NEO4J_URI` | Verificado | S |
| T4 | Medio | `backend/tests/unit/services/test_scoring_pipeline.py:180-215` | El pipeline se prueba con collectors falsos; ningún test une collectors reales + pivots + scoring (oculta A1/A2) | Verificado | M |
| B1 | Bajo | `config/collectors.yaml:24`; `backend/app/core/config.py:184`; `backend/app/collectors/http.py:81-90` | `retry.retry_on_status` se valida pero nunca se usa (mapeo fijo en código) | Verificado | S |
| B2 | Bajo | `backend/app/collectors/http.py:43-45`; `http_technologies.py:58` | El límite de tamaño lee el cuerpo entero antes de comprobarlo; los "64 KiB" se recortan después | Verificado | S |
| B3 | Bajo | `backend/app/collectors/resilience.py:382-383`, `:464-465` | Errores permanentes propios de un target (URL inválida, "response too large") abren el breaker para todos | Verificado (lectura) | S |
| B4 | Bajo | `backend/app/services/orchestrator.py:270-271`; `resilience.py:453-459` | La espera del rate limiter ocupa un hueco del semáforo y no la acota `timeout_seconds` | Verificado (lectura) | S |
| B5 | Bajo | `backend/app/services/orchestrator.py:99-101` | Un run sin collectors aplicables (p. ej. `/collectors/{deshabilitado}/run`) marca `FAILED` sobre una investigación completada | Verificado (lectura) | S |
| B6 | Bajo | `backend/app/api/v1/scores.py:26,57`; `backend/app/domain/score.py:211-239` | `Contribution` sin `provenance_kind/is_inference`; `CategoryScore` sin `is_synthetic`; modelos de dominio como DTO | Verificado | S |
| B7 | Bajo | `backend/app/scoring/{confidence,exposure}.py:34/32`; `backend/app/api/v1/health.py:8` | Imports contra las capas: `scoring → services.errors`; `neo4j` fuera de `app/graph` (ADR-004) | Verificado | S |
| B8 | Bajo | `http_technologies.py:44-45`, `crtsh.py:97`, `tls_certificate.py:64`, `api/rate_limit.py:239` | Límites con valor por defecto literal en código (CLAUDE.md: "nunca literales") | Verificado | S |
| B9 | Bajo | `backend/app/api/middleware.py:130-136` | El rate limit se indexa por cualquier cookie presentada: rotar cookies falsas evita el límite por IP | Verificado (lectura) | S |
| B10 | Bajo | `backend/app/services/auth.py:107` | Login fallido guarda SHA-256 sin sal (64 bits) del email tecleado: reversible por diccionario | Verificado (lectura) | S |
| B11 | Bajo | `backend/app/collectors/base.py:158-180`; `backend/app/services/persistence.py:95` | `derived_from` no se valida: puede apuntar a ids inexistentes (rompe la trazabilidad, regla 8) | Verificado (lectura) | S |
| B12 | Bajo | `backend/app/services/investigations.py:150` | Duplicar conserva el `owner_id` de la original: la copia de un admin pertenece al analista | Verificado (lectura) | S |

---

## 3. Detalle de los hallazgos

### C1 — El Exposure Score se infla al re-escanear · Crítico · Verificado + reproducido
- **Qué ocurre.** Cada ejecución inserta findings nuevos (`FindingPersister.persist`, `persistence.py:95`) y
  `ExposureService.run` puntúa `uow.findings.list_all(...)` (`exposure.py:267`) sin deduplicar: el mismo email, la misma brecha o
  la misma IP aportan una vez por ejecución hasta `max_occurrences`. Lo mismo ocurre con `POST /collectors/{name}/run`.
- **Por qué importa.** Es la métrica principal del producto; viola la reproducibilidad (SPECS §31) y el usuario ve subir su
  exposición por pulsar "Scan" otra vez. ADR-021 lo lista como riesgo (a), pero sigue sin resolver y nada lo avisa en la API.
- **Cómo comprobarlo.** Con el pipeline de `test_scoring_pipeline.py` ejecutado 3 veces sobre `example.com` (SQLite en memoria):
  `run 1: findings=6 total=16.87`, `run 2: findings=12 total=28.57`, `run 3: findings=18 total=36.73` (crédito 6,53 → 13,07 → 19,60).
- **Corrección sugerida (M).** Deduplicar candidatos por "misma exposición" antes de `max_occurrences`: clave
  `(rule_id, entity_id del finding o (type, normalized_value, sujeto))` quedándose con la mejor aportación; para brechas, la
  clave natural incluye el nombre de la brecha y la cuenta. Como alternativa mínima, puntuar solo los findings de la última
  ejecución por `(collector, target)`. Requiere ADR (cambia resultados) y test de regresión "N ejecuciones ⇒ mismo total".

### C2 — Datos personales en `graph_outbox` tras el borrado total · Crítico · Verificado + reproducido
- **Qué ocurre.** `entity_upsert_event` guarda en `payload` `normalized_value` y `display_name` (`outbox.py:28-34`).
  `graph_outbox.investigation_id` no tiene FK por diseño (ADR-015 (3)) y ningún código purga filas: `mark_processed` solo pone
  `processed_at` (`graph/sync.py:169-171`). `InvestigationService.delete` (`investigations.py:207-231`) solo añade otra fila.
  Además el payload es innecesario: `GraphSyncService` relee PostgreSQL por id (ADR-020 (1)). `last_error` también puede
  guardar texto de excepciones.
- **Por qué importa.** SPECS §20 exige "eliminar completamente una investigación y sus evidencias"; emails, nombres y teléfonos
  del objetivo sobreviven indefinidamente en la BD (y en sus backups). El ADR-015 no recoge esta desviación.
- **Cómo comprobarlo.** Tras ejecutar y borrar la investigación del probe anterior: `outbox rows after delete: 23`, p. ej.
  `upsert_entity {"type": "email", "normalized_value": "jroe@example.com", ...}`. También: `select payload from graph_outbox`.
- **Corrección sugerida (M).** (1) Payload solo con ids/tipo (el sync no lo usa). (2) Al aplicar `delete_investigation`,
  borrar todas las filas del outbox de esa investigación (y purgar periódicamente las procesadas). (3) Migración que limpie los
  payloads existentes. (4) Quitar la exclusión del test T1. ADR nuevo que sustituya ADR-015 (3).

### A1 — Pivot a dominios de proveedores genéricos · Alto · Verificado
- **Qué ocurre.** `email_basics` emite siempre un `domain` DERIVED con el dominio del buzón (`email_basics.py:52-68`); `domain`
  está en `execution.pivot_finding_types` (`config/settings.yaml:24`) y `_pivot` crea el target hijo sin filtrar
  (`orchestrator.py:344-370`). `generic_email_providers` solo se usa en ER (`config.py:130`, `analyzers/features.py:61-64`).
- **Por qué importa.** Investigar `persona@gmail.com` lanza DNS, RDAP, TLS y crt.sh sobre `gmail.com` (carga innecesaria a crt.sh,
  posible "response too large"), y sus subdominios, IPs y la organización registrante ("Google LLC") puntúan como exposición
  de la persona (infraestructura, identidad). Desvirtúa el score y contradice la minimización.
- **Cómo comprobarlo.** Leer las líneas citadas; con `max_pivot_depth: 1` el hijo `domain gmail.com` se programa con todos los
  collectors de dominio.
- **Corrección sugerida (S).** Excluir de los pivots los dominios de `generic_email_providers` (moverlos a una lista compartida,
  p. ej. `execution.pivot_exclude_domains`), o no pivotar sobre `domain` cuando procede de `email_basics`. Test con un email de
  gmail que no cree targets hijo.

### A2 — Reglas de exposure sin noción de sujeto · Alto · Verificado
- **Qué ocurre.** `_finding_candidates` filtra solo por `finding_types`, `min_confidence` y `metadata_equals`
  (`exposure.py:148-159`). Consecuencias: (a) `rdap_ip` emite `organization` del titular de la red (`rdap_ip.py:171`) y, tras el
  pivot `domain → ip_address`, el proveedor de hosting suma en `identity.organization` ("An organization is publicly linked to
  the target"); (b) `phone_basics` emite el propio número tecleado como `phone` DERIVED sin `origin` (`phone_basics.py:72-78`) y
  suma en `contact.phone` ("Phone numbers are publicly discoverable") aunque no se descubrió nada; (c) `url_analysis` hace lo
  mismo con el host de la URL tecleada (`metadata.origin = "url_host"`, no excluido).
- **Por qué importa.** La explicación mostrada al usuario es falsa para esas aportaciones (SPECS §11 "explicable"); ADR-018 (7)
  solo excluye `user_seed`, pero el eco del input entra por otros collectors.
- **Cómo comprobarlo.** Leer las líneas citadas; un target `phone` sin más datos produce Contact > 0.
- **Corrección sugerida (M).** Marcar como eco del input (`origin` común, p. ej. `user_input`) todo finding que solo
  re-expresa el target y excluirlo igual que `user_seed`; añadir a las reglas un filtro de sujeto/colector
  (`collectors:` o `metadata_equals: {role: registrant}`) para que `identity.organization` solo cuente al registrante del
  dominio objetivo. Cambia `scoring.yaml` ⇒ cambia `scoring_hash` (anotarlo en ADR).

### M1 — Falso positivo de ER email↔username sin contexto · Medio · Verificado + reproducido
- **Qué ocurre.** Para email vs username, `string_similarity` (local-part compacto == handle) y `cross_reference`
  (`_handles_match`, `features.py:115-119`) miden la **misma** igualdad (0,50 + 0,15). `source_diversity` usa la unión de las fuentes
  de ambas entidades (`features.py:111-112`), y esas fuentes incluyen las de sus atributos (`entity_resolution.py:146`): un email
  enriquecido por dns/gravatar/hibp ya satura el factor. No mide fuentes que respalden el **par**.
- **Por qué importa.** La fase 5 pide que la similitud sola nunca supere `link_threshold` sin contexto; aquí sí lo hace, y la
  arista CORRELATED suma en `correlation.possible_same_entity`. Con handles comunes (`info`, `admin`, `contact`) genera enlaces
  espurios.
- **Cómo comprobarlo.** `score_pair(email "info@example.org" con 3 fuentes, username "info" con github_api)` ⇒
  `{'string_similarity': 1.0, 'shared_context': 0.0, 'source_diversity': 1.0, 'cross_reference': 1.0} score= 0.8` (umbral 0,75).
- **Corrección sugerida (M).** `cross_reference` no debe repetir la igualdad de handles cuando ya la mide `string_similarity`
  (o exigir `shared_context > 0` para enlazar); `source_diversity` = fuentes de los `finding_ids` propios de cada lado (no de
  atributos). Recalibrar pesos en YAML con tests del ejemplo de SPECS §8.

### M2 — SSRF en `http_technologies` · Medio · Verificado
- **Qué ocurre.** `is_valid_url` acepta cualquier IP literal (`validation.py:56-63`) y `http_technologies` hace GET a la URL y
  a sus redirecciones sin comprobar que el destino sea público (`http_technologies.py:43-48`, `:100-111`).
- **Por qué importa.** Un analista puede hacer que el worker consulte `http://169.254.169.254/`, `http://127.0.0.1:8000/` o hosts
  internos (acceso a sistemas privados, SPECS §33 / regla 6). Mitigado porque el collector está desactivado por defecto
  (`config/collectors.yaml:92-94`) y solo un admin lo activa.
- **Cómo comprobarlo.** Crear target `url` `http://127.0.0.1:8000/api/v1/health` con el collector activado.
- **Corrección sugerida (S).** Resolver el host y rechazar IPs no `is_global` antes de cada petición y de cada redirección
  (y en `tls_certificate`); opcionalmente rechazar en la validación del target.

### M3 — Datos personales en logs vía `str(exc)` · Medio · Verificado + reproducido
- **Qué ocurre.** El orquestador loguea `detail=str(exc)` en `correlation_failed`, `confidence_failed`, `exposure_failed` y
  `collector_persist_failed` (`orchestrator.py:226,243,251,314`); el engine no usa `hide_parameters=True` (`session.py:28-37`).
  El `str()` de un error de SQLAlchemy incluye `[parameters: …]`. `graph/sync.py:120` persiste un texto similar en `last_error`.
- **Por qué importa.** ADR-013 y SPECS §23 piden no registrar datos sensibles; la redacción por nombre de clave no lo cubre.
- **Cómo comprobarlo.** Un `IntegrityError` con el valor `jroe@example.com` en una inserción: `"jroe@example.com" in str(exc)` ⇒ `True`.
- **Corrección sugerida (S).** `create_async_engine(..., hide_parameters=True)` y loguear solo el tipo de excepción (como ya hace
  el executor).

### M4 — Borrar un target no borra sus datos · Medio · Verificado
- **Qué ocurre.** `findings.target_id` es `ON DELETE SET NULL` (`models/finding.py:24`) y `remove_target`
  (`investigations.py:123-137`) solo borra la fila del target; findings, evidencias, entidades y los targets pivot hijos
  (`targets.parent_target_id` SET NULL) se quedan y siguen entrando en correlación y Exposure.
- **Por qué importa.** Si el usuario quita un objetivo erróneo (p. ej. el email de otra persona), sus datos siguen visibles y
  puntuando; contradice la expectativa de la API (`DELETE /targets/{id}`) y la minimización.
- **Cómo comprobarlo.** Escanear, borrar el target y listar `/findings?investigation_id=` (siguen ahí con `target_id: null`).
- **Corrección sugerida (M).** Decidir por ADR: borrar en cascada findings/evidencias del target y de sus hijos pivot, y
  re-ejecutar correlación + scoring; o marcar los findings como retirados y excluirlos.

### M5 — Investigación atascada en `RUNNING` · Medio · Verificado (lectura)
- **Qué ocurre.** `max_tries = 1` (`workers/settings.py:122`); si el proceso worker muere (OOM, SIGKILL) no se ejecuta `_finish`
  y el estado queda `RUNNING`. `request_scan` rechaza `QUEUED/RUNNING` con 409 (`investigations.py:26,251-252`) sin detectar
  ejecuciones caducadas. Solo se sale con `close` + `reopen`.
- **Corrección sugerida (M).** Guardar `run_started_at` (ya existe el audit `run_started`) y permitir re-escanear si supera
  `investigation_timeout_seconds` + margen, o un job de limpieza.

### M6 — La correlación ya no es idempotente tras la Fase 7 · Medio · Verificado (lectura)
- **Qué ocurre.** `ConfidenceService` añade `metadata.confidence_factors` y cambia `confidence` en relaciones y entidades
  (`confidence.py:248-256`, `:275`). En la siguiente ejecución, `CorrelationService` compara el registro guardado con uno
  provisional sin esos campos (`correlation.py:157`, `:180`): siempre difieren ⇒ `update` + evento de outbox para **todas**
  las relaciones (y entidades cuya confianza dependa de la frescura), que la confianza vuelve a reescribir.
- **Por qué importa.** Contradice ADR-019 (1) ("la segunda ejecución … solo escribe lo nuevo") y multiplica el outbox (agrava C2).
- **Corrección sugerida (S).** Comparar ignorando `confidence` y `metadata.confidence_factors`, o conservar esos campos al
  reconstruir el registro.

### M7 — Reglas de exposure inalcanzables · Medio · Verificado
- **Qué ocurre.** `person_name` y `email` solo los emite `seed_pivot` (comprobado con grep sobre `collectors/builtin`), cuyos
  findings se excluyen; `identity.person_name` (6 pt) y `contact.email` (hasta 12 pt) nunca puntúan con datos reales.
- **Por qué importa.** La escala real queda por debajo de 100 y la UI mostrará categorías siempre a 0 sin explicar por qué.
- **Corrección sugerida (S).** Documentarlo en `scoring.yaml`/ADR como reglas "para collectors futuros" o redistribuir puntos.

### M8 — Borrado de una investigación en ejecución · Medio · Verificado (lectura)
- **Qué ocurre.** `DELETE /investigations/{id}` no comprueba `QUEUED/RUNNING` (`api/v1/investigations.py:89-97`,
  `services/investigations.py:207-210`). La cascada protege la BD (las inserciones posteriores fallan por FK), pero las tareas
  del worker siguen consultando fuentes externas hasta terminar.
- **Por qué importa.** Se siguen haciendo consultas sobre un objetivo cuyo borrado pidió el usuario.
- **Corrección sugerida (S).** 409 si está en curso (o cancelar el job arq antes de borrar).

### T1–T4 — Calidad de los tests · Medio · Verificado
- **T1** `test_investigations.py:246` excluye `graph_outbox` del recuento de filas residuales: el test que debería detectar C2
  lo da por bueno. Corrección (S): contar también el outbox salvo el evento `delete_investigation` pendiente.
- **T2** `test_running_the_investigation_again_keeps_the_history` (`test_scoring_pipeline.py:447-455`) solo comprueba
  `len(scores) == 2`; añadir `scores[0].exposure == scores[1].exposure` haría fallar C1 hoy.
- **T3** 13 tests de `test_queries_inmemory.py` se saltan sin `OSINT_TEST_NEO4J_URI`; la paridad de semántica solo se verificó
  manualmente (ADR-020 (5)). Corrección (S): job de CI con Neo4j o marcarlos `integration` explícitamente.
- **T4** El pipeline de scoring usa collectors falsos (`dns_like`, `hibp_like`…); ningún test combina collectors reales con
  fixtures + pivots + scoring, por eso A1/A2 pasan desapercibidos. Corrección (M): test de pipeline con `email_basics`,
  `rdap_ip` y `phone_basics` sobre fakes de DNS/HTTP.
- Positivo: tests deterministas (reloj y sleep inyectados), golden de confidence/exposure con YAML congelado, invariantes de
  explicabilidad (Σ contribuciones == `raw_points`), test que edita un peso en una copia del YAML.

### B1–B12 — Bajos (resumen)
- **B1** `retry_on_status` está en `collectors.yaml:24` y en `RetryConfig` (`config.py:184`) pero `raise_for_status_mapped` usa un
  mapeo fijo: cambiar la config no cambia nada. Usarlo o eliminarlo (S).
- **B2** El hook de tamaño hace `await response.aread()` antes de comparar (`http.py:43-45`): una respuesta chunked enorme se
  lee entera en memoria; los 64 KiB de `http_technologies` se recortan tras leerlo todo. Leer en streaming con tope (S).
- **B3** `PermanentCollectorError` cuenta para el breaker (`resilience.py:382-383`, `:464-465`): 5 targets con URL inválida
  (`url_analysis.py:59`) o "response too large" abren el circuito para el resto. Excluir errores propios del input (S).
- **B4** `acquire` del rate limiter dentro del semáforo y fuera de `asyncio.timeout` (`orchestrator.py:270-271`,
  `resilience.py:453-459`): con `username_github` (60/h) o crt.sh (1/5 s) y muchos targets, los huecos quedan dormidos (S).
- **B5** Sin outcomes ⇒ `FAILED` (`orchestrator.py:99-101`); `POST /collectors/{deshabilitado}/run` sobre una investigación
  `COMPLETED` la deja `FAILED`. Rechazar el run (422/409) o conservar el estado (S).
- **B6** `Contribution` no expone `provenance_kind`/`is_inference` (solo texto en `explanation`); `GET /scores/{id}/categories/{name}`
  devuelve `CategoryScore` sin `is_synthetic` (regla de Fase 8); `ExposureScore`/`CategoryScore` de `app/domain` se usan como
  `response_model` en lugar de DTOs de `app/schemas` (S).
- **B7** `app/scoring` importa `app/services/errors` (decisión abierta en ADR-021) y `api/v1/health.py:8` importa `neo4j`
  (ADR-004: solo `app/graph`). Mover las excepciones a `domain` y tipar con un protocolo (S).
- **B8** Valores por defecto literales: `max_redirects=3`, `max_body_bytes=64*1024`, `max_results=2000`, `port=443`,
  `MAX_TRACKED_KEYS=100_000`. Llevarlos a YAML (S).
- **B9** `_principal` usa el digest de cualquier cookie (`middleware.py:130-136`): un cliente no autenticado rota cookies
  aleatorias y cada una tiene su propio cubo. Contar por IP hasta que la credencial se valide (S).
- **B10** `email_sha256` = SHA-256 sin sal truncado a 16 hex (`auth.py:107`): si se pegó la contraseña en el campo email, se
  puede atacar por diccionario offline. Usar HMAC con secreto o no guardarlo (S).
- **B11** Ni `validate_output` ni el persister comprueban que `derived_from` apunte a findings existentes de la misma
  investigación (S).
- **B12** `duplicate` copia `owner_id` (`investigations.py:150`): la copia que hace un admin sigue siendo del analista (S).

---

## 4. Desviaciones respecto a la spec y los ADR

| Desviación | Dónde | ¿Justificada? |
|---|---|---|
| Relaciones de `relation_hint` derivadas = DERIVED (no OBSERVED) | ADR-019 (4) | **Sí**: aplica la regla 3; mejor que lo planeado. |
| `/health/ready` exige Neo4j configurado | ADR-020 | Sí, documentada; impacto en despliegues sin Neo4j aceptado. |
| Cuarto evento `delete_relationship`, `GraphStore.clear()` | ADR-020 | Sí. |
| Tabla `score_contributions` creada en la Fase 7 (no existía) | ADR-021 | Sí (hueco del plan). |
| Migración `0004` en vez de `0003` | ADR-022 | Sí (trivial). |
| `viewer` lee **todas** las investigaciones, incluido `GET /evidence/{id}` con contenido bruto | ADR-022 (4) | **Parcial**: resuelve la contradicción de la fase, pero da a cualquier viewer acceso a datos personales de todas las investigaciones; requiere decisión explícita de producto. |
| `POST /collectors/{name}/run {target_id}` ejecuta sobre **todos** los targets | ADR-022 | **No** tal como está expuesto: la API acepta `target_id` y hace otra cosa sin avisarlo en la respuesta. Documentarlo en OpenAPI o ampliar `JobQueue` con `target_ids`. |
| `app/scoring` importa `app/services/errors` | ADR-021 | No (decisión abierta; ver B7). |
| Exposure sin deduplicar | ADR-021 riesgo (a) | **No**: documentado como riesgo pero produce resultados incorrectos (C1). |
| `graph_outbox` sin FK ⇒ sobrevive al borrado | ADR-015 (3) | **Parcial**: el motivo (que el borrado de Neo4j sobreviva) es válido, pero no contempla payload con datos personales ni purga (C2). No documentado. |
| `retry_on_status` sin efecto | config | No documentado (B1). |
| `neo4j` importado en `api/v1/health.py` | ADR-004 | No documentado (B7). |
| Ningún analyzer emite findings INFERRED/CORRELATED; candidatos [review, link) no se persisten | ADR-019 (5), ADR-021 (c) | Sí, fuera de alcance; el código está preparado. |
| `OSINT_SECRET_KEY` sin uso; `/metrics` sin autenticación | ADR-022 | Sí, documentados como riesgo; revisar en Fase 13. |
| `docs/SPEC.md` y `phase-01.md` no existen | — | Inconsistencia de nombres en la petición/documentación; la spec es `SPECS.md`. |

---

## 5. Lo que está bien

- **Provenance impuesta por el modelo**: `Finding._check_provenance` (OBSERVED exige evidencia y prohíbe `derived_from`;
  INFERRED/CORRELATED exigen `derived_from`), cadena de `NormalizationStep` validada, claves de metadata con pinta de secreto
  rechazadas; `Relationship` impide CORRELATED fuera de la correlación y exige `match_score` en `POSSIBLY_SAME_AS`.
- **Contrato de collectors** (`validate_output`) estricto y llamado en cada intento; los collectors nunca escriben en BD
  (regla 2): solo `FindingPersister`, en una transacción, con fuentes y evidencias verificadas.
- **Executor**: clasificación clara de errores, sin reintento de errores desconocidos, mensajes saneados y acotados, breaker
  consultado antes de cada reintento, fail-closed si falla el rate limiter, `CancelledError` propagado.
- **Ids deterministas (uuid5)** para entidades/relaciones/conflictos y sync del grafo basado en estado (no en payload): orden de
  eventos irrelevante, rebuild equivalente.
- **Scoring explicable y configurable**: todo de `scoring.yaml`, `scoring_hash` en cada Score, contribuciones enlazadas a
  findings/relaciones, histórico nunca sobrescrito, confidence y exposure separados, caps por provenance.
- **API**: control de acceso uniforme vía `Resources.investigation` (404 para lo ajeno) en todos los recursos hijos revisados;
  errores RFC 9457 sin eco de valores; `Evidence.content` solo en su endpoint.
- **Auth**: argon2id con hash señuelo y `to_thread`, tokens de 256 bits solo como SHA-256, cookie `HttpOnly; Secure;
  SameSite=Strict`, CSRF derivado sin estado y comparación en tiempo constante, Bearer manda sobre cookie, tokens no crean tokens,
  API keys cifradas con Fernet y nunca devueltas.
- **Minimización** en GitHub/GitLab/Gravatar/HIBP (sin email ni clave en evidencia), sin cabeceras ni cuerpos en logs.
- **Calidad estática** impecable (mypy strict, ruff, black) y verificación con PostgreSQL/Neo4j/Redis reales documentada en ADRs.

---

## 6. Plan de corrección (lotes de una sesión)

Cada lote sigue el protocolo de CLAUDE.md (tests, ruff, black, mypy, arranque) y añade un ADR con las decisiones.

**Lote 1 — Privacidad y borrado** (C2, M3, M8, T1, B10) · ~1 sesión
1. Payload del outbox solo con ids; al aplicar `delete_investigation` borrar las filas del outbox de esa investigación;
   purga de eventos procesados; migración que vacíe payloads existentes.
2. `hide_parameters=True` y logs solo con tipo de excepción; sanear `last_error`.
3. 409 al borrar una investigación `QUEUED/RUNNING` (o cancelar el job).
4. Test de borrado que incluya `graph_outbox`; HMAC (o eliminar) del digest de email del login fallido.

**Lote 2 — Corrección del Exposure Score** (C1, A2, M7, T2, B6) · ~1 sesión
1. ADR con la definición de "misma exposición" y deduplicación en `ExposureCalculator` (clave por entidad/valor/sujeto).
2. Origen común para findings que solo re-expresan el input (`phone_basics`, `url_analysis`) excluido como `user_seed`.
3. Filtro de sujeto/colector en reglas (`identity.organization` solo registrante del dominio objetivo); documentar reglas
   inalcanzables. Regenerar golden si cambia el YAML de referencia.
4. Test "N ejecuciones ⇒ mismo total"; `is_inference` en contribuciones e `is_synthetic` en la categoría (DTOs en `app/schemas`).

**Lote 3 — Pivots, ER y correlación** (A1, M1, M6, T4) · ~1 sesión
1. Exclusión de proveedores genéricos en pivots (lista compartida en `settings.yaml`).
2. Rediseño de `source_diversity` y `cross_reference` (sin doble conteo) y recalibrado de pesos con el ejemplo de SPECS §8 y
   el caso `info@` ↔ `info`.
3. Comparación idempotente en `CorrelationService` ignorando campos de la Fase 7.
4. Test de pipeline con collectors reales sobre fakes DNS/HTTP (email gmail, IP con RDAP, teléfono).

**Lote 4 — Resiliencia y superficie de red** (M2, M5, B1, B2, B3, B4, B5) · ~1 sesión
1. Bloqueo de destinos no públicos en `http_technologies` (y redirecciones) y en `tls_certificate`.
2. Detección de ejecuciones caducadas para salir de `RUNNING`.
3. Usar `retry_on_status`, lectura en streaming con tope, errores de input fuera del breaker, espera del rate limiter acotada
   y fuera del semáforo, rechazo de runs sin collectors aplicables.

**Lote 5 — Deuda y coherencia** (M4, T3, B7, B8, B9, B11, B12, desviaciones de §4) · ~1 sesión
1. Decisión y migración para el borrado de un target (cascada o retirada de findings) con re-correlación.
2. Excepciones de servicio a `app/domain` (o mover servicios de scoring a `app/services`); quitar `neo4j` de `health.py`.
3. Literales a YAML; rate limit por IP para credenciales no validadas; validación de `derived_from`; owner en `duplicate`.
4. CI con Neo4j para la paridad de consultas; documentar en OpenAPI el comportamiento real de `/collectors/{name}/run` y la
   decisión sobre el alcance del rol `viewer`.
