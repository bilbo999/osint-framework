# Arquitectura

Documento vivo. Las decisiones se registran como ADR: un ADR aceptado solo se cambia
añadiendo otro que lo sustituya ("Supersedes ADR-00X"). Especificación: [SPECS.md](SPECS.md).
Plan por fases: [phases/](phases/). Reglas de trabajo: [../CLAUDE.md](../CLAUDE.md).

## 1. Visión general

```text
 React + Mantine + Cytoscape (frontend/)      CLI Typer (HTTP o ASGI in-process)
                 └──────────────┬──────────────────────┘
                                ▼
                  FastAPI /api/v1 (app/api) ──► services (app/services)
                                                   │ encola
                                                   ▼
          arq + Redis ──► worker: Orchestrator ──► ResilientExecutor ──► Collector.collect()
                                │ (asyncio, token bucket, circuit breaker)     │ list[Finding] (+Evidence)
                                ▼                                              │
                     FindingPersister ◄────────────────────────────────────────┘
                                │ PostgreSQL = fuente de verdad
                                ├─► analyzers: normalizers, EntityResolver, CorrelationEngine
                                ├─► scoring: ConfidenceService, ExposureService
                                ├─► graph_outbox ──► GraphSyncService ──► Neo4j (proyección)
                                └─► reports: HTML / JSON / CSV / PDF
```

Dependencias permitidas (solo hacia la derecha):
`api → services → (collectors | analyzers | scoring | graph | reports) → repositories → models → domain`.
`app/domain` = contratos Pydantic puros sin I/O; `app/models` = ORM; `app/schemas` = DTOs de API.
Cadena de datos (SPECS.md §32): Evidence (raw) → Finding (normalized_value + normalization_steps)
→ Entity → Relationship → INFERRED/CORRELATED → Exposure; cada paso guarda el id del anterior.

## 2. ADRs

**ADR-001 — Estructura del repositorio.** Monorepo: `backend/` (paquete `app`, `pyproject.toml`
y `uv.lock` propios), `frontend/`, `config/` (YAML compartido), `collectors/` (plugins externos
por ruta), `docs/`, `scripts/`, `docker/`. Contratos de dominio en `app/domain`, separados del ORM
(`app/models`) y de los DTOs (`app/schemas`) para que esquema de BD y API evolucionen por separado.
*Descartado:* `pyproject.toml` en la raíz (mezcla tooling Python/Node y complica la imagen Docker).

**ADR-002 — Ejecución asíncrona.** **arq** (cola nativa asyncio sobre Redis) encola
`run_investigation`; dentro del job un `asyncio.TaskGroup` lanza los collectors en paralelo con
semáforo global (`execution.max_concurrent_collectors`) y **token bucket por collector en Redis**
(compartido entre workers). `execution.backend: inline` ejecuta lo mismo en proceso (tests, CLI).
*Descartado:* Celery (síncrono, collectors async incómodos); `BackgroundTasks` (se pierde al reiniciar).

**ADR-003 — Persistencia.** SQLAlchemy 2.x `AsyncSession` + asyncpg, modelos `Mapped[...]` en
`app/models/<agregado>.py` con `naming_convention`; solo `app/repositories` emite SQL, servicios vía
Unit of Work. Alembic async con autogenerate (nunca editar una migración aplicada). Tipos portables
(`Uuid`, `JSON().with_variant(JSONB)`) ⇒ tests de repositorio en SQLite. Entidades en una tabla `entities`.
*Descartado:* una tabla por tipo de entidad (11 tablas casi iguales y joins polimórficos).

**ADR-004 — PostgreSQL vs Neo4j.** PostgreSQL es la fuente de verdad; Neo4j una proyección
reconstruible. Cada alta/cambio de entidad o relación escribe en la misma transacción una fila en
`graph_outbox`; `GraphSyncService` (job `sync_graph`) la aplica con `MERGE` idempotente por `id`.
`osint graph rebuild` regenera Neo4j desde cero. Solo `app/graph` importa el driver de Neo4j.
*Descartado:* doble escritura desde servicios (inconsistencia si falla una de las dos bases).

**ADR-005 — Autenticación y secretos.** Contraseñas argon2id; sesión opaca de servidor (token de
256 bits en cookie `HttpOnly; Secure; SameSite=Strict`, solo su SHA-256 en `user_sessions`) + CSRF
por cabecera; tokens personales `osk_…` hasheados para CLI. Roles `admin|analyst|viewer`. API keys:
entorno primero; las de la UI cifradas con Fernet (`OSINT_ENCRYPTION_KEY`), nunca devueltas ni logueadas.
*Descartado:* JWT (revocación difícil); OIDC (excesivo para despliegue local, ampliable después).

**ADR-006 — Entity resolution.** Merge exacto por `(type, normalized_value)` solo para
`auto_merge_entity_types`; para el resto, blocking + score ponderado (Jaro-Winkler con rapidfuzz,
contexto, diversidad de fuentes, referencias cruzadas). ≥ `link_threshold` crea `POSSIBLY_SAME_AS`
(CORRELATED, con evidencias); persona/organización/username nunca se fusionan. Umbrales y pesos en
`settings.yaml → entity_resolution`. *Descartado:* clustering transitivo (A≈B≈C ⇒ identidades falsas).

**ADR-007 — Confidence.** `confidence = min(provenance_caps[kind], Σ wᵢ·fᵢ)` con cinco factores
en [0,1]: fiabilidad de fuente, calidad de evidencia, coincidencia de entidad, corroboración y
frescura. Pesos, topes y tablas en `scoring.yaml → confidence`; el desglose se persiste con el valor.
El valor del collector es provisional (`provisional_confidence`) y siempre se recalcula.
*Descartado:* confianza fijada por cada collector (no comparable entre fuentes ni configurable).

**ADR-008 — Exposure Score.** 7 categorías con `max_points` que suman 100 (validado al cargar).
Cada regla aporta `points × confidence × provenance_multiplier` en sus `max_occurrences` mejores
elementos (una vez por exposición, ADR-024); la categoría satura en `max_points` y la suma de las
categorías es la puntuación **bruta**. La puntuación que se presenta es la **normalizada** respecto
al máximo alcanzable con los collectors que de verdad funcionaron en la investigación:
`normalizada = bruta / máximo_alcanzable × 100`, siempre acompañada de la **cobertura**
(`máximo_alcanzable / 100`) y de la **versión de la escala** (`scale_version`); una categoría sin
nada alcanzable es "no evaluada", nunca 0 (detalle en ADR-029). Se guarda `Score` (+ `scoring_hash`,
`scale_version` y la instantánea que lo hace reproducible) y una fila de `score_contributions` por
aportación ⇒ cada componente es clicable hasta sus findings.
*Descartado:* modelo ML u opaco (no explicable), suma sin saturación (una categoría lo domina todo) y
puntuación sobre 100 fijo sin normalizar (confunde "no medido" con "sin exposición").

**ADR-009 — UI, grafo y PDF.** Mantine v8 (accesible, completo, sin Tailwind) + TanStack Query
(polling de progreso) + React Router + tipos generados con openapi-typescript. Grafo con
Cytoscape.js (`react-cytoscapejs`, layout fcose). PDF con WeasyPrint desde la misma plantilla
Jinja2 del HTML (extra `pdf`, instalado en Docker). *Descartado:* shadcn/ui (Tailwind + código
copiado); Sigma.js (menos interacción); ReportLab (maquetación duplicada); SSE (polling basta).

**ADR-010 — Demo offline.** Con `OSINT_DEMO_MODE=true` los collectors **reales** se ejecutan contra
transportes sintéticos inyectados por `deps` (`DemoTransport` httpx, `DemoResolver` DNS, fetcher TLS)
que sirven `backend/app/demo/data/`, con `deps.synthetic=True` y API keys ficticias ⇒ todo sale
`is_synthetic=True`. `osint demo load` crea investigaciones de ejemplo. UI, API e informes muestran
"DEMO / SYNTHETIC DATA" (`demo.banner`). *Descartado:* collectors "replay" falsos (no prueban el
código real); grabar respuestas reales (datos personales reales en el repositorio).

**ADR-011 — CLI sobre la API.** La CLI es un cliente httpx de la API REST: `--api-url` contra un
servidor o `--local` con `httpx.ASGITransport(create_app())` en proceso. Siempre pasa por routers,
auth, validación y auditoría, sin duplicar lógica (SPECS.md §18).
*Descartado:* CLI llamando a servicios directamente (se salta auth, validación y auditoría).

**ADR-012 — Contrato de collectors y provenance.** `Collector` declara metadatos `ClassVar`
validados por `metadata()`; `collect(target) -> list[Finding]` y cada Finding transporta su
`Evidence` en el campo transitorio `evidence`. El modelo impone las reglas de provenance (§A.1) y
`validate_output()` impide INFERRED/CORRELATED o tipos/fuentes no declarados. Descubrimiento por
paquete, módulo, ruta y entry point. *Descartado:* `collect()` devolviendo otro tipo (rompe SPECS.md §4).

**ADR-013 — Logging y observabilidad.** structlog JSON con contextvars (`investigation_id`,
`collector`, `target`) y redacción por `logging.redact_keys`. Cada ejecución emite `collector_run`
con los campos de SPECS.md §23 y se persiste en `collector_runs`. Métricas Prometheus en `/metrics`.
*Descartado:* loguear cuerpos HTTP (riesgo de filtrar datos personales y secretos).

**ADR-014 — Tests.** Unitarios sin red ni BD real (respx, resolvers DNS falsos, `deps.clock`);
repositorios sobre SQLite; integración (`-m integration`) contra servicios reales indicados por
`OSINT_TEST_*`, saltados si faltan; un e2e del pipeline completo en modo inline + demo. Cobertura
backend ≥ 80 % desde la Fase 12. *Descartado:* testcontainers obligatorio (exige Docker siempre).

**ADR-015 — Detalles de persistencia de la Fase 2.** Desviaciones/precisiones sobre phase-02.md:
(1) `app/domain/records.py` añade los registros persistidos fuera del contrato de collectors
(`Investigation`, `CollectorRun`, `Entity`, `Relationship`, `Score`, `Report`, `AuditEvent`,
`OutboxEvent`) para que los repositorios nunca devuelvan objetos ORM; también `repositories/reports.py`
y `services/errors.py`. (2) `evidence` tiene columna `metadata` (JSON): al truncar a
`max_content_bytes` se guarda `{"truncated": true, "original_size_bytes", "original_sha256"}` y
`evidence.sha256` sigue siendo el del contenido original; `evidence_to_domain` reconstruye esas filas
con `model_construct` (el validador de hash no aplica a un prefijo). (3) Borrado total: todas las FKs a
`investigations` son `ON DELETE CASCADE`; `audit_log` también cae en cascada y el evento
`investigation.deleted` se guarda con `investigation_id=NULL`; `graph_outbox.investigation_id` **no** tiene
FK para que `delete_investigation` sobreviva hasta que Neo4j se limpie. (4) `sources` es un catálogo global
(PK = `name`) con FK desde `evidence.source` y `findings.source`; `persist()` falla (`MissingSourceError`)
si un finding referencia una fuente ni aportada ni existente, y (`MissingEvidenceError`) si referencia
evidencia ni adjunta ni almacenada; todo ocurre en una sola transacción. (5) `naming_convention["uq"]`
incluye `constraint_name`. (6) `reopen` devuelve a `COMPLETED` si hubo `collector_runs`, si no a `DRAFT`.
(7) SQLite (tests) activa `PRAGMA foreign_keys=ON` en `create_engine` para que los cascades se prueben.
(8) La migración `0001` parte de autogenerate revisado a mano; `alembic check` limpio sobre SQLite.

**ADR-016 — Detalles de ejecución de la Fase 3.** Precisiones/desviaciones sobre phase-03.md:
(1) *Executor.* Además de lo descrito, el breaker se consulta antes de **cada** reintento (si se abrió
mientras esperaba, se corta y gana el último error) y un `RateLimitedError.retry_after` mayor que
`retry.backoff_max_seconds` no se espera: se devuelve `RATE_LIMITED` en el acto (una fuente que pide más
paciencia de la que un hueco de collector puede gastar no debe frenar la investigación). Las excepciones
no previstas (`RuntimeError`, errores de librerías) son `ERROR` **sin reintento** y solo conservan el
nombre del tipo; los mensajes de `CollectorError` se sanean (`key=…`, `token=…` → `[REDACTED]`) y se
acotan a 200 caracteres. Si el rate limiter falla (p. ej. Redis caído) el resultado es `ERROR`
(fail-closed: no se toca la fuente sin limitar). `MissingApiKeyError` lanzado por un collector es
`SKIPPED` y no cuenta como fallo del breaker; un target no soportado también es `SKIPPED`.
(2) *Observabilidad.* El evento `collector_run` y las métricas los emite el **orquestador** tras persistir
(así reflejan el estado final real). El campo `target` del log es el **id** del target (más `target_type`),
no su valor: el valor puede ser un email o un nombre y SPECS.md §23 pide no guardar datos sensibles
innecesarios. `httpx`/`httpcore` se silencian a WARNING porque sus INFO incluyen la URL completa (la query
puede llevar credenciales). `/metrics` se expone en la Fase 8.
(3) *Orquestador.* Pivots "en streaming" (un hijo se lanza en cuanto su padre termina, sin esperar a toda
la oleada). Las escrituras (persistencia y creación de targets) se serializan con un `asyncio.Lock`
por investigación: orden determinista, pocas conexiones y compatibilidad con SQLite de un solo
conexión en tests. `max_findings_per_collector` se aplica aquí (los findings sobrantes se descartan con
`collector_findings_truncated`). Si falla la persistencia de un collector, este pasa a `ERROR`
(`persistence_failed`), se intenta guardar el `collector_run` sin findings y la investigación sigue.
Timeout de investigación ⇒ nunca `COMPLETED` (como mucho `COMPLETED_WITH_WARNINGS`); cancelación ⇒
`FAILED` y se propaga; una investigación cerrada durante la ejecución no se reabre. Dedupe de pivots por
`(TargetType, valor.casefold())`; mapeo `FindingType → TargetType` en `PIVOT_TARGET_TYPES`. Se añadió
un parámetro final opcional `clock` al constructor (tests deterministas) y la auditoría
`investigation.run_started` / `investigation.run_finished` (`AuditRepository.latest_by_action`).
(4) *Progreso.* `progress()` solo lee la BD (lo puede responder la API aunque el job corra en un worker):
último `collector_run` por (collector, target) y, mientras la investigación está `QUEUED`/`RUNNING`,
`PENDING` para los pares planificados (lista guardada en `run_started`) aún sin terminar. `RUNNING` no
se puede distinguir de `PENDING` porque `FindingPersister` escribe el run al terminar; si la UI
(Fase 9a) lo necesita habrá que persistir un run en curso.
(5) *Cola y worker.* `ArqJobQueue` no fija `_job_id` (arq retiene el resultado y rechazaría relanzar la
misma investigación); marcar `QUEUED` es responsabilidad de quien encola (Fase 8). `InlineJobQueue`
espera a que termine. El cliente `httpx` compartido y el engine viven mientras viva el proceso worker y se
cierran en `on_shutdown` (interpretación de "cerrar al terminar el job": evita reconstruir pools por job
sin fugar conexiones). `max_tries = 1`: reintentar un job interrumpido duplicaría findings; el orquestador
marca `FAILED` al cancelarse. `job_timeout = investigation_timeout_seconds + 60` para que el timeout
interno actúe primero.
(6) *HTTP y entorno.* `build_http_client(http, *, timeout_seconds, transport=None)` aplica el límite
`http.max_response_bytes` (cabecera `Content-Length` y tamaño real) y sigue redirecciones; además de
`raise_for_status_mapped` se ofrece `mapped_http_errors()` (timeouts → `CollectorTimeoutError`, otros
`httpx.RequestError` → `TransientCollectorError`, sin conservar la URL). `load_environment()` completa
`os.environ` con `.env` (las claves de API tienen nombres arbitrarios declarados por cada collector, no
caben en `EnvSettings`); usa `python-dotenv`, ya instalado como dependencia de pydantic-settings.
(7) *Pendiente de validar con servicios reales.* El script Lua del `RedisRateLimiter` y el worker arq
se probaron contra `fakeredis[lua]` (efímero, no añadido al proyecto): `ArqJobQueue` → worker arq real →
`RedisRateLimiter` → orquestador → SQLite terminó en `COMPLETED` con su finding. El simulador no soporta
`INFO` ni la ida y vuelta `NOSCRIPT` por TCP (se esquivaron en esa prueba); no son defectos del código.
El test de integración contra Redis real (`OSINT_TEST_REDIS_URL`) y `docker compose up -d redis && arq …`
no se pudieron ejecutar porque Docker no estaba en marcha en la máquina de desarrollo.

### ADR-017 — Fase 4a: normalizadores y collectors de dominio (decisiones de implementación)
(1) *Normalizadores.* Un paso solo se registra si cambia el valor; un valor ya canónico tiene `steps == []`.
`normalize_phone` acepta `default_region` y exige número válido según `phonenumbers` (los rangos ficticios
`+1 555 01xx` **no** lo son: los tests de teléfono usan números válidos o `is_possible_number`).
`registrable_domain` usa `tldextract` con `suffix_list_urls=()` y `cache_dir=None` (snapshot incluido, sin red
ni escritura en disco); se añadió `public_suffix()`.
(2) *Dependencias.* `CollectorDependencies.dns_resolver/tls_fetcher` son opcionales; si faltan, los collectors
usan `DnspythonResolver()` / `SocketTlsFetcher()`. `DefaultDependencyFactory.create` construye un único
resolver compartido con los `nameservers` y el `timeout_seconds` de `dns_records` (no hay resolver por collector).
(3) *TLS.* `NoCertificateError` (permanente) significa «el host no sirve TLS»: el collector devuelve `[]` en vez
de error. No se valida la cadena de confianza; `metadata` registra `expired`, `hostname_mismatch` y
`self_signed` (lo que habría fallado). `value` del finding `certificate` = serial en hex minúscula de longitud
par (`canonical_serial`), igual en TLS y crt.sh para que ambos converjan en la misma entidad. `sans` de TLS
conserva los comodines tal como los presenta el certificado; los de crt.sh están normalizados (sin `*.`).
(4) *DNS.* `mail_security` emite también `spf_policy` con `present=false` cuando no hay SPF (simétrico a
DMARC `policy="absent"`). CNAME → `subdomain` si cuelga del dominio objetivo, `domain` si no.
(5) *RDAP.* Se consulta el dominio registrable (los registros no responden por subdominios). El bootstrap IANA
se cachea por proceso (`clear_bootstrap_cache()` para tests). Solo se emite `organization` del registrante si
no está redactado y tiene `org`; nunca nombres de persona (minimización, SPECS.md §33).
(6) *crt.sh.* Consulta `q=%.dominio`; se descartan nombres fuera del dominio objetivo, el propio apex como
subdominio y entradas sin `id` entero. `max_results` se aplica sobre las entradas ordenadas por `id`.

### ADR-018 — Fase 4b: collectors de IP, email, username, URL, teléfono y semillas (decisiones)
(1) *Claves opcionales.* `Collector.metadata()` ya no exige `requires_api_key == (api_key_env is not None)`:
`api_key_env` con `requires_api_key=False` es una clave **opcional** (GitHub: sube la cuota). Sigue siendo
error `requires_api_key=True` sin `api_key_env`. El executor solo salta (SKIPPED) los que la requieren.
(2) *HIBP.* `HttpHibpClient` siempre pide `truncateResponse=false` (hacen falta fecha y clases de datos);
la opción `truncate_response` de `collectors.yaml` se sustituye por `old_breach_years: 5` (umbral de
`metadata.older_than_5_years`, no un literal en código). La clave solo viaja en la cabecera `hibp-api-key`;
ni el email ni la URL se guardan en evidencia (`source_url=None`, `request_summary` genérico).
Sin cliente inyectado ni clave, el collector lanza `MissingApiKeyError`.
(3) *GeoIP.* `maxminddb` NO es dependencia del proyecto (import perezoso, `PermanentCollectorError` si falta
o no existe el `.mmdb`); la licencia de GeoLite2 es aparte. `MockGeoIpReader` y `MockHibpClient` leen
`app/demo/data/*.json` (sintéticos).
(4) *Minimización.* GitHub/GitLab/Gravatar guardan en `metadata` **y en la evidencia** solo los campos
permitidos (`login`, `profile_url`, `created_at`, contadores, `state`); `name/company/location/blog`
solo con `options.include_profile_fields: true`. GitHub 403 con `x-ratelimit-remaining: 0` ⇒ `RateLimitedError`.
(5) *URL.* `url_analysis` emite además un finding `url` (DERIVED) que lleva los `NormalizationStep` de la URL
(`remove_default_port`…); dominio/subdominio/TLD cuelgan de él por `derived_from`. `url` se añade a sus
`data_types` (desviación respecto a la tabla de la fase). `http_technologies` sigue las redirecciones a mano
(máx. 3, solo http/https); el hook del cliente compartido ya limita el tamaño total y solo se leen 64 KiB.
(6) *Teléfono.* `normalize_phone(..., require_valid=False)` acepta números *posibles*: los rangos ficticios
`+1 555 01xx` no son «válidos» para libphonenumber, pero la fase exige E.164 y región para ellos. `phone_basics`
emite `phone` si es posible (con `metadata.valid` real) y solo `phone_metadata(valid=false)` si no lo es.
(7) *Semillas.* `seed_pivot` emite DERIVED con evidencia `computed` y `metadata.origin="user_seed"`; el
`PERSON_NAME` solo para targets `person`. Fase 7 debe excluir `origin="user_seed"` del Exposure.
(8) *reverse_dns / email_basics.* El `domain` derivado (registrable del PTR, dominio del email) es DERIVED
con `derived_from`, no OBSERVED, para respetar la regla 3 de CLAUDE.md.

### ADR-019 — Fase 5: entity resolution y motor de correlación (decisiones de implementación)
(1) *Ids deterministas.* `Entity`, `Relationship` y `Conflict` usan `uuid5` sobre su clave natural
(`app/domain/entity.py`); es lo que hace idempotente a `CorrelationService.run()`: la segunda ejecución encuentra
cada fila por id y solo escribe lo nuevo o cambiado (cada alta/cambio escribe también `graph_outbox`:
`upsert_entity`, `upsert_relationship`, `delete_relationship`). La arista de `relationships` coincide con su
restricción única `edge`; `POSSIBLY_SAME_AS` se guarda una sola vez con los ids en orden canónico.
(2) *Merge exacto.* Los tipos de `never_auto_merge_entity_types` (persona, organización, username) tienen **una
entidad por fuente**: el mismo nombre de dos fuentes son dos entidades enlazadas por candidato (similitud 1.0),
nunca una; repetirlo dentro de una fuente sí se deduplica. `is_synthetic` forma parte de la identidad: datos de
demo y reales no se fusionan ni se comparan. `host_entity_type()`: `domain` solo si el valor es el dominio
registrable, si no `subdomain` (§A.5).
(3) *Sujeto de un hint / atributos.* El sujeto de `relation_hint` se busca (sin distinguir mayúsculas) y, si no
existe, se **crea implícito**: `finding_ids=[]` y `attributes["relation_hint_subject"]` con los findings que lo
nombran (rastro). Un atributo sin hint busca su sujeto por: `domain_registration` (su propio valor) → `derived_from`
→ target del finding; si nada lo identifica queda sin adjuntar (no se inventa dueño).
(4) *Provenance de relaciones.* Una relación declarada por la fuente es OBSERVED si al menos un finding que la
afirma es OBSERVED y **DERIVED** si todos son derivados (desviación respecto a "relation_hint ⇒ OBSERVED": un
`domain` derivado del email no es un hecho observado, regla 3 de CLAUDE.md). `POSSIBLY_SAME_AS` es siempre
CORRELATED, `created_by="correlation"`, `confidence = MatchScore.score` (provisional hasta la Fase 7) y
`metadata.match_score` = features + pesos + score. `Relationship` valida estas reglas.
(5) *ER.* Solo person/organization/username/email entran en blocking (claves comparables entre tipos:
`johnsmith`, inicial+apellido). Cada par se puntúa por sí solo (sin transitividad) y se conserva si
≥ `review_threshold`; el tope `max_candidates_per_entity` se aplica de forma voraz por score. Los candidatos entre
`review` y `link` se devuelven en `ResolutionResult.candidates` pero **no se persisten** (la UI de revisión queda
fuera de alcance). `shared_context` usa claves `target`/`evidencia`/`derivación`; dos emails del mismo dominio solo
cuentan si no es un proveedor genérico (`generic_email_providers`).
(6) *Config nueva* en `entity_resolution` (con valores en `settings.yaml`): `source_diversity_saturation`,
`generic_email_providers` y `functional_attributes` (registrador, país, ASN, `not_after` del certificado; cada uno
con `value_from`, `compare_within` y `scope`). Conflicto = valores distintos (tras normalizar mayúsculas y
formato de fechas) **de al menos dos fuentes**; ambos se guardan. El país solo se compara dentro de la misma
`basis` (país de registro ≠ ubicación GeoIP).
(7) *Persistencia.* Migración `0002_conflicts`: tabla `conflicts` (única por investigación/entidad/atributo) y columnas
nuevas con `server_default` en `entities` (`finding_ids`, `sources`, `is_synthetic`, `corroborated_by`) y
`relationships` (`evidence`, `created_by`, `metadata`); `finding_ids` de la relación = ids de su evidencia. Una
`POSSIBLY_SAME_AS` que deja de producirse (umbral más estricto) se **retira** y encola `delete_relationship`; las
relaciones declaradas nunca se retiran. La migración se probó sobre SQLite y sobre PostgreSQL 17 real (`upgrade`,
`check`, `downgrade`, ver (9)). Los `server_default` de las columnas nuevas se declaran también en los modelos para que `alembic check`
(`compare_server_default=True`) quede limpio; en PostgreSQL el autogenerado `DEFAULT 0` de un booleano no sería válido, por eso se usa `sa.false()`.
(8) *Orquestador.* Recibe `correlation: CorrelationRunner | None` (último parámetro, opcional) y la ejecuta una
vez tras persistir todos los findings si hubo algún collector con éxito y findings. Es best-effort: un fallo se
registra (`correlation_failed`) y no cambia el estado de la investigación. El worker la cablea con `CorrelationService`.
(9) *Verificación con Docker (2026-11-21).* Con contenedores desechables `postgres:17-alpine` y `redis:7-alpine`
(puertos 55432/56379, contraseña temporal solo en el comando, sin tocar `.env` ni el `docker-compose.yml`; ya
eliminados): `pytest -m integration` pasa entero (7 tests: migraciones `0001`→`0002` ida y vuelta con `alembic check`
sin deriva en PostgreSQL, JSONB, `RedisRateLimiter` contra Redis real); nuevo
`tests/integration/test_postgres_correlation.py` ejecuta `CorrelationService` dos veces sobre PostgreSQL (JSONB,
defaults, aristas únicas, consulta `metadata->'match_score' ? 'features'`) y comprueba la idempotencia. Además se
ejecutó `arq app.workers.settings.WorkerSettings` real: `ArqJobQueue` → worker → `RedisRateLimiter` (script Lua) →
orquestador → `seed_pivot` → PostgreSQL → correlación terminó `completed` (4 entidades, 6 relaciones: 3 declaradas
DERIVED por el collector y 3 `POSSIBLY_SAME_AS` CORRELATED, 10 eventos de outbox). Con ello queda cerrado el punto
pendiente (7) de ADR-016 (el script Lua y el worker arq contra Redis real). Esa ejecución confirma la desviación (4): los
hints de `seed_pivot` son DERIVED y no deben salir como OBSERVED.

### ADR-020 — Fase 6: Neo4j y grafo (decisiones de implementación y desviaciones)
(1) *Estado-no-payload.* `GraphSyncService` relee PostgreSQL por id: una fila de relación que ya no existe significa
"borrar" (cubre `delete_relationship`), así el orden de eventos en un lote es irrelevante y un payload obsoleto nunca
gana. Cada relación arrastra la carga de sus extremos (upsert idempotente) aunque su propio evento fallara.
(2) *Fallos.* Lote en bloque; si falla se reintenta evento a evento (el culpable queda pendiente con `attempts+1` y
`last_error`, el resto avanza; en un mismo `drain` no se reintenta). `GraphUnavailableError` (Neo4j caído o credenciales
rechazadas) detiene el drenaje sin tocar `attempts`: el outbox acumula. No hay tope de intentos (un evento venenoso se
reintenta en cada drenaje; añadir un límite requeriría config nueva).
(3) *Semántica común de consultas* (documentada en `store.py`, verificada contra ambos stores con la misma batería):
`neighbors` = alcanzables en ≤ `depth` saltos no dirigidos por aristas con `confidence ≥ min` y nodos del tipo pedido
(el inicial siempre); orden (distancia, id); el inicial cuenta para `limit`; las aristas devueltas son **todas las
cualificantes entre los nodos devueltos** (inducidas, no solo las del camino). `subgraph` con `min_confidence` descarta
nodos que **se quedan** aislados por el filtro; un nodo que nunca tuvo aristas se conserva.
(4) *Aislamiento*: todo se filtra por `investigation_id`; los extremos de una arista se emparejan por id **e**
investigación. `rebuild(None)` hace `clear()` de **todos** los `:Entity` de la base Neo4j (no solo los de PostgreSQL), por
eso es el único modo de purgar huérfanos; úsese solo con una base dedicada.
(5) *Verificación con Docker real (2026-11-22)*: `neo4j:5-community` con el healthcheck de `cypher-shell`; la misma batería de
queries pasa contra `InMemoryGraphStore` y Neo4j real, más 6 tests de integración (constraints, upsert idempotente,
propiedades, `delete_investigation`, sync + `rebuild` equivalentes, error de conexión). `/health/ready` verificado con
Neo4j parado (503, `graph: fail`).

**Desviaciones respecto a `phase-06.md`** (las marcadas ⚠ contradicen directamente lo planeado):
- ⚠ `/health/ready` cambia su contrato de la Fase 2: ahora `checks` = `{database, graph}` y Neo4j **no configurado**
  (sin `NEO4J_PASSWORD`) también da 503. Se actualizaron los tests de la Fase 2. No se añadió Redis (el docstring antiguo
  lo mencionaba; la fase solo pide Neo4j).
- ⚠ Eventos de outbox: la fase lista tres (`upsert_entity`, `upsert_relationship`, `delete_investigation`) pero la Fase 5 ya
  emite un cuarto, `delete_relationship`; se soporta.
- ⚠ `GraphStore` gana `delete_relationships(investigation_id, ids)` y `clear()` (necesarios para el evento anterior y para
  `rebuild(None)`); la firma de la fase no los incluye.
- ⚠ Test de la Fase 3 `functions == [run_investigation]` actualizado (ahora incluye `sync_graph`).
- Config nueva `graph.sync_interval_seconds` (5–60, `settings.yaml` + `GraphSection`): el worker registra `sync_graph`
  también como cron (la fase solo pedía el job) para drenar el outbox al volver Neo4j.
- Solo se crean constraint de unicidad para nodos (`Entity.id`); para relaciones, índices por tipo sobre `id` (no
  unicidad: no verificado en Community). `GraphNode.value` = `display_name` o, si falta, `normalized_value`.
- Añadidos no previstos: `CytoscapeGraph.truncated`, `is_inference` por arista (regla 3 de CLAUDE.md),
  `GraphQueryService.neighbors`, y métodos de repositorio aditivos (`OutboxRepository.list_pending(after_id)`,
  `mark_failed`, `EntityRepository/RelationshipRepository.get_many`, `InvestigationRepository.list_ids`).
- No se encola `sync_graph` al terminar una investigación; el cron lo cubre (latencia ≤ `sync_interval_seconds`).
- Riesgo: `neighbors` usa caminos de longitud variable (sin APOC); en hubs muy densos con `max_expand_depth` alto el
  coste crece. Con el valor por defecto (3) es aceptable.

### ADR-021 — Fase 7: Exposure Score + Confidence (decisiones de implementación y desviaciones)
(1) *Orden y fallos.* Tras la correlación el orquestador ejecuta `ConfidenceService` y después `ExposureService`; si la
confidence falla no se calcula el exposure (saldría de confidences provisionales) y ningún fallo cambia el estado de la
investigación. Se puntúa si **al menos un collector terminó en SUCCESS** (aunque no devolviera findings: exposure 0 = "no
hay nada público"); sin ningún SUCCESS no hay `Score` (un 0 solo significaría "no pudimos mirar"). Un fallo de la
correlación no impide puntuar (sin corroboraciones ni relaciones).
(2) *Corroboración.* `fuentes_independientes = 1 + fuentes distintas` de `Entity.corroborated_by` (lo que persistió la
Fase 5); lo que el usuario tecleó (`user_seed`) nunca cuenta como fuente independiente, ni en findings ni en relaciones.
(3) *Relaciones y entidades.* `for_relationship` agrega los findings de soporte con las mismas 5 claves: fiabilidad,
calidad de evidencia y frescura = **media**; corroboración = fuentes distintas no-seed; `entity_match` = score de ER
(`metadata.match_score.score`) para CORRELATED/INFERRED (0 si falta) y 1.0 para las declaradas. Sin findings de soporte
solo quedan los valores `default` de las tablas. El desglose se guarda en `relationship.metadata.confidence_factors`. La
confidence de cada entidad es el máximo de la de sus findings (lo que la Fase 5 dejó como provisional). Cada cambio
encola su evento de outbox (el grafo lo relee). Un `CorrelationService.run` posterior reescribe la confidence de la
relación con su valor provisional hasta el siguiente cálculo: el orden fijo del orquestador lo deja siempre coherente.
(4) *Exposure.* `contribución = points × confidence × multiplicador`, ordenadas por (-puntos, id) para que el resultado no
dependa del orden de entrada; `capped = raw_points >= max_points`; nada se redondea (Σ contribuciones == `raw_points` exacto).
Los findings `user_seed` y las relaciones apoyadas **solo** en seeds no puntúan. `Score.is_synthetic` = algún finding de
entrada es sintético. `Score.confidence` (columna obligatoria 0..1) = media de la confidence de lo que contribuye (0 si
nada); es informativa y nunca sustituye al exposure.
(5) *Persistencia.* `scores` (+ `breakdown` JSON con el resumen por categoría) y la nueva tabla `score_contributions`
(`position` conserva el orden; FK a finding/relación con `ON DELETE SET NULL` para que retractar una relación no borre el
histórico). Cada cálculo inserta un `Score` nuevo; `latest_exposure` devuelve el último. `findings.confidence_factors` y
`findings.severity` se escriben en lote (`FindingRepository.update_scoring`) y se leen con `list_scoring`.
(6) *Reproducibilidad.* Los tests golden usan una copia congelada del YAML (`tests/unit/scoring/golden/scoring.yaml`) para
que afinar `config/scoring.yaml` no rompa los valores calculados a mano; otro test edita un peso en una copia temporal del
YAML y comprueba que cambian el total y el `scoring_hash`. El factor de frescura usa `math.exp2(-edad/semivida)`
(equivale a `0.5 ** (edad/semivida)`; evita literales numéricos en `app/scoring`).
(7) *Verificación con PostgreSQL real (2026-11-22).* Migración 0003 con `alembic check` sin deriva, ida y vuelta
`0003 ↔ 0002`, y ciclo completo confidence + exposure con JSONB (2 tests de integración nuevos; los de migraciones y
correlación de fases previas siguen verdes).

**Desviaciones respecto a `phase-07.md`** (las marcadas ⚠ contradicen directamente lo planeado):
- ⚠ La fase da por hecha la tabla `score_contributions` "de la Fase 2", pero **no existía** (solo `scores` y las columnas
  `findings.confidence_factors/severity`). Se añadieron el modelo `ScoreContributionRow` y la migración `0003`.
- ⚠ Firmas ampliadas respecto a las de la fase (compatibles, con valores por defecto): `ExposureScore` gana `id` (para
  enlazar contribuciones) y `confidence`; `ExposureCalculator(cfg, scoring_version=1)` (el modelo exige `scoring_version`
  y `ExposureConfig` no la tiene; el servicio pasa la real); `for_relationship(..., evidence_kinds=None)` (sin él la
  calidad de evidencia de una relación no es calculable: la firma de la fase no recibe las evidencias).
- ⚠ La fase pone `ConfidenceService`/`ExposureService` en `app/scoring/`, pero necesitan `InvestigationNotFound/ClosedError`
  de `app/services/errors.py`: `scoring` importa hacia arriba (contra el orden de capas de CLAUDE.md). Solo importa un
  módulo de excepciones; mover los servicios a `app/services/` o las excepciones a `domain` queda como decisión abierta.
- ⚠ Alcance añadido: la fase no menciona recalcular **entidades** ni relaciones en el grafo; se recalculan y encolan al
  outbox (ver 3). Se extrajeron `entity_upsert_event`/`relationship_upsert_event` a `app/repositories/outbox.py` y
  `services/correlation.py` los reutiliza (mismos nombres `OP_*` reexportados; el test de sincronía con el grafo sigue igual).
- `config/scoring.yaml`: solo cambian las `explanation` de `credential.breach` y `historical.old_breach` (el doble conteo
  intencionado, como pide la fase); por tanto cambia su `scoring_hash`. Ningún peso ni umbral.
- Nuevos: `Finding.is_user_seed` + `USER_SEED_ORIGIN` en el dominio (`seed_pivot` mantiene su constante propia),
  `EvidenceRepository.kinds_by_ids`, `ScoreRepository.add_exposure/get_exposure/latest_exposure`, `FindingScoring`.
- Riesgos: (a) [resuelto en ADR-024] el exposure **no deduplica**: dos fuentes que reportan el mismo email, o una investigación relanzada
  (los findings se acumulan por ejecución desde la Fase 3), suman cada una hasta `max_occurrences` y la saturación por
  categoría es el único freno; deduplicar por (tipo, valor, target) exigiría decidir cuándo dos hallazgos son "la misma
  exposición" (p. ej. la misma brecha en dos cuentas sí cuenta dos veces). (b) `ScoreRepository.latest` desempata por `id`
  si dos scores comparten `created_at` (solo ocurre con reloj congelado). (c) Ningún analyzer emite aún findings
  INFERRED/CORRELATED; su `entity_match` está implementado y probado, pero solo se ejercita en tests.

### ADR-022 — Fase 8: API REST, autenticación y auditoría (decisiones de implementación y desviaciones)
(1) *Autenticación.* Cookie de sesión opaca (`HttpOnly; Secure; SameSite=Strict`, 256 bits, solo su SHA-256 en
`user_sessions`) o `Authorization: Bearer osk_…`. **El Bearer manda sobre la cookie** (uno inválido es 401, nunca cae a
la cookie), lo que hace coherente que el CSRF solo se exija a las peticiones con cookie. Caducidad por inactividad
(`session_idle_timeout_minutes`, ventana deslizante) y absoluta (`session_absolute_timeout_hours`) comprobadas con el reloj
inyectable; una sesión caducada se borra. Login: un usuario inexistente/inactivo se verifica contra un hash señuelo (misma
respuesta, tiempo comparable) y el argon2 corre en `asyncio.to_thread`. Un token **no puede crear tokens** (solo una sesión).
(2) *CSRF sin estado.* `csrf = sha256("csrf:" + token_de_sesión)`: no se almacena ni necesita `OSINT_SECRET_KEY` (un atacante
que no puede leer la cookie `HttpOnly` no puede calcularlo). Se devuelve en el login y en una cookie legible
`<cookie>_csrf`; se exige en POST/PUT/PATCH/DELETE con sesión (login exento).
(3) *Rate limit.* Ventana fija de 60 s por credencial (digest) o IP, y límite propio de login por IP; Redis en producción
(`INCR`+`EXPIRE`, **fail-open** si Redis cae) y memoria en tests. `/health*` y `/metrics` exentos. La IP es `request.client`
(no se confía en `X-Forwarded-For`): tras un proxy hará falta una lista de proxies de confianza.
(4) *Autorización.* admin: todo; analyst: solo **sus** investigaciones (lectura y escritura; 404 en las ajenas, nunca 403);
viewer: **lectura de todas** y ningún cambio (403 en escritura). Colecciones de recursos hijos (findings, evidencia, scores…)
heredan la regla de su investigación.
(5) *Errores.* Todo error es `application/problem+json` (RFC 9457) con `type: urn:osint:problem:<slug>`, `request_id` y, en
422, la lista de campos **sin eco del valor enviado**. Los errores inesperados son un 500 genérico (la traza va al log).
(6) *Auditoría.* Toda operación mutante y todo login (éxito/fallo) escribe en `audit_log` con `actor = user:<id>`; el login
fallido guarda un digest del email tecleado (un fallo típico es pegar la contraseña en el campo email), nunca contraseñas,
tokens ni claves. Las filas ligadas a una investigación desaparecen con ella (borrado total, Fase 2): solo sobrevive
`investigation.deleted`.
(7) *Collectors.* `collector_overrides` (enabled/timeout/rate limit; `null` en el PATCH quita el override) se fusionan **sobre**
`collectors.yaml`; `collector_secrets` guarda la clave cifrada con Fernet más `last4` (vacío si la clave es corta). El entorno
manda sobre la BD. El worker lee ambas cosas al inicio de **cada** ejecución (`CollectorRuntimeProvider`), así que un cambio
aplica sin reiniciar. Sin `OSINT_ENCRYPTION_KEY`, guardar una clave es 503 (nunca se guarda en claro).
(8) *Respuestas.* `is_synthetic` en todo DTO (el de la investigación para lo que no lo trae; el export lo activa también si algún
finding es sintético). `Evidence.content` solo en `GET /evidence/{id}`; el export lo incluye únicamente si
`reports.include_raw_evidence`. Los findings exponen `is_fact`/`is_inference`; las relaciones, `is_inference`. Sin camino entre dos
entidades: 200 con `found:false`. Sin score aún: 404. Nombres de esquema `Page_<Item>_` verificados estables en OpenAPI.
(9) *Verificación (2026-11-23).* PostgreSQL real: `0004` sube/baja/sube y `alembic check` sin deriva; flujo completo de la API
(login, CRUD, scan inline, JSONB, borrado en cascada, claves cifradas) en `test_api_postgres.py`. Arranque real con `uvicorn`:
39 paths `/api/v1` (47 operaciones), `/health/ready` ok, login con cookie endurecida. 802 tests, ruff, black, mypy y
`npm run build` en verde.

**Desviaciones respecto a `phase-08.md`** (las marcadas ⚠ contradicen directamente lo planeado):
- ⚠ La migración se llama `0004_auth_and_overrides.py`, no `0003_…`: el `0003` ya lo ocupa `score_contributions` (Fase 7).
- ⚠ `POST /collectors/{name}/run {target_id}` **no limita la ejecución a ese target**: encola el collector sobre todos los targets
  compatibles de la investigación del target. Acotarlo exige ampliar `JobQueue`, `InvestigationRunner` y la firma del job arq
  (contratos de las Fases 3/7 que la fase no autoriza a cambiar). Decisión abierta: añadir `target_ids` a esos tres contratos.
- ⚠ Se tocaron firmas públicas existentes aunque la fase no lo indicaba (todo aditivo, con valores por defecto): `InvestigationService`
  gana `actor`/`owner_id` (kw-only) y `update`/`remove_target`/`request_scan`; `InvestigationOrchestrator` gana `runtime=`;
  `progress()` delega en el nuevo `ProgressService` y `CollectorProgress`/`RUN_STARTED_ACTION` viven en `services/progress.py`
  (se reexportan desde `orchestrator`, los tests antiguos no cambian). Motivo: la API no tiene orquestador y no puede construir uno.
- ⚠ `viewer` lee **todas** las investigaciones (la fase dice "viewer lectura" y a la vez "404 para ajenas"; no pueden cumplirse a
  la vez sin un mecanismo de compartir que la fase no define). Ver (4).
- ⚠ Se añadió configuración no prevista: `app.default_page_size` y `app.max_page_size` (la fase daba "máx 500" como literal, y la regla
  de CLAUDE.md exige límites en YAML); `investigations.owner_id` pasa a FK a `users` (`ON DELETE SET NULL`, con índice).
- Añadidos no listados: `app/api/rate_limit.py`, `app/services/{access,progress}.py`, `app/domain/auth.py`, `app/reports/base.py`
  (contrato `ReportRenderer`: sin renderer, `POST /reports` y `/download` dan 501), repos `users.py`/`collector_settings.py`,
  `GET /auth/tokens`, `OSINT_ADMIN_PASSWORD` para `osint admin create-user` no interactivo (`getpass` ignora stdin en un pipe) y
  helpers de test (`tests/unit/api/{harness,helpers}.py`). Los tests por recurso se agruparon (entities+relationships, scores+reports+audit).
- `OSINT_SECRET_KEY` sigue sin usarse (ver 2); el export de grafo y `graph/{id}` devuelven elementos Cytoscape, no `Subgraph`.
- Riesgos: (a) `/metrics` no autentica: debe quedar solo en la red de monitorización; (b) cada petición con sesión escribe
  `last_seen_at`; (c) un `timeout_seconds` por override mayor que el máximo de `collectors.yaml` se topa con el timeout del cliente
  HTTP compartido (se fija al arrancar el worker) hasta reiniciarlo; (d) `POST /scan` con `InlineJobQueue` bloquea hasta terminar (solo
  tests y `--local`); (e) sin lista de proxies de confianza el rate limit cuenta la IP del proxy (ver 3).

### ADR-023 — Revisión 1 (lote 1): privacidad y borrado (sustituye a ADR-015 (3) en lo que toca al outbox)
Corrige C2, M3, M8, T1 y B10 de `docs/review/review-fase-1-8.md`.
(1) *Outbox sin datos personales.* `graph_outbox.payload` de entidades solo lleva `{"type"}` (el sync relee PostgreSQL por id,
ADR-020 (1)); `last_error` guarda solo el nombre de la excepción. Migración `0005` vacía los payloads de entidad existentes,
limpia `last_error` y elimina los eventos de investigaciones ya borradas (no es reversible a propósito).
(2) *Borrado total.* `InvestigationService.delete` borra antes los eventos pendientes de esa investigación y encola solo
`delete_investigation`; al aplicarlo, `GraphSyncService` borra también todas las filas del outbox de esa investigación (incluida
la propia). Los eventos procesados se purgan tras `graph.outbox_retention_hours` (config nueva, 24 h; 0 = de inmediato).
(3) *Borrar una investigación `QUEUED`/`RUNNING` ⇒ 409* (`InvestigationBusyError`): no se cancela el job arq.
(4) *Logs.* El engine usa `hide_parameters=True` y los fallos de correlación/confidence/exposure/persistencia se loguean solo
con el tipo de excepción.
(5) *Login fallido.* El digest del email tecleado pasa de SHA-256 sin sal a HMAC-SHA-256 con `OSINT_SECRET_KEY` (clave que
hasta ahora no se usaba); si no está configurada no se registra digest. El campo de auditoría se llama ahora `email_hmac`.
(6) *Pendiente.* La migración `0004` no es ejecutable sobre SQLite (ALTER de constraints); las migraciones se verifican solo con
PostgreSQL (la `0005` se probó con `upgrade`/`check`/`downgrade`/`upgrade` sobre `postgres:17-alpine`).

### ADR-024 — Revisión 1 (lote 2): corrección del Exposure Score (resuelve el riesgo (a) de ADR-021 y amplía su (4))
Corrige C1, A2, M7, T2 y B6 de `docs/review/review-fase-1-8.md`.
(1) *"Misma exposición".* Dentro de una regla, dos findings son la misma exposición si coinciden en `(type, normalized_value,
sujeto)`, donde el sujeto es la `relation_hint` del finding (`(subject_type, subject_value)`: un subdominio, IP o certificado
es el mismo hecho lo pregunte quien lo pregunte) y, si la fuente no declaró ninguna, el `target_id` (la misma brecha en dos
cuentas/targets distintos **sí** cuenta dos veces, como pedía ADR-021). Se deduplica **antes** de `max_occurrences` y se conserva
la mejor contribución (desempate por id, el resultado no depende del orden de entrada). Las relaciones ya son únicas por
arista. El doble conteo `credential.breach` + `historical.old_breach` sigue siendo intencionado (reglas distintas).
Resultado: re-escanear acumula findings (Fase 3) pero no cambia el score; el ejemplo de la revisión (3 ejecuciones sobre
`example.com`) pasa de 16,87 → 28,57 → 36,73 a 13,33 → 13,33 → 13,33 (la primera ejecución baja porque el mismo email que reportaban dos fuentes ya cuenta una vez).
(2) *Eco del input.* `phone_basics` (el número tecleado) y `url_analysis` (la IP literal de la URL tecleada) marcan sus findings
con `metadata.origin = "user_seed"` (`USER_SEED_ORIGIN`), igual que `seed_pivot`: no puntúan ni cuentan como fuente
independiente (ADR-018 (7), ADR-021 (2)). `url_host` desaparece como `origin` (queda `seed_field: "url_host"`).
(3) *Filtro de colector en reglas.* `ExposureRule.collectors` (lista de nombres de colector; vacía = cualquiera) se suma a
`finding_types` y `metadata_equals`. `identity.organization` pasa a `collectors: [rdap_domain]` + `metadata_equals: {role:
registrant}`: solo cuenta el registrante del dominio objetivo, no el titular de la red de una IP del hosting (`rdap_ip`).
Cambia `config/scoring.yaml` ⇒ cambia `scoring_hash` (los scores históricos conservan el suyo). Ningún peso ni umbral.
La copia congelada `tests/unit/scoring/golden/scoring.yaml` no cambia (no contiene esa regla ni usa el filtro).
(4) *Reglas inalcanzables (M7), documentadas.* Con los collectors incorporados nada puede llegar a `identity.person_name`,
`contact.email` ni —tras (2)— `contact.phone`: solo `seed_pivot`/`phone_basics` emiten esos tipos y son eco del input. Se
conservan como reglas reservadas para collectors futuros que los *descubran* (directorios públicos, APIs con licencia); hasta
entonces Contact (15 pt) y 6 pt de Identity no son alcanzables y la escala real máxima es inferior a 100. Queda anotado en
la cabecera de `scoring.yaml`. No se redistribuyeron puntos para no cambiar la escala sin una decisión de producto.
(5) *DTOs y etiquetas de inferencia (B6).* `Contribution.provenance_kind` (obligatorio; instantánea del finding/relación) y
`is_inference` (INFERRED/CORRELATED); `CategoryScore.is_synthetic`. La API devuelve DTOs de `app/schemas/score.py`
(`ExposureScoreRead`, `CategoryScoreRead`, `ContributionRead`) en vez de modelos de dominio, tanto en `GET /scores/{id}` como en
`GET /scores/{id}/categories/{name}`. `is_synthetic` de una categoría = alguna de sus contribuciones procede de datos
sintéticos (para relaciones, de algún finding de soporte).
(6) *Persistencia.* Migración `0006`: `score_contributions.provenance_kind` (NOT NULL) con relleno desde el finding/relación y,
si el sujeto fue retractado (FK `SET NULL`), `CORRELATED` para reglas `correlation.*` y `OBSERVED` para el resto: un
histórico nunca convierte una inferencia en hecho. `is_synthetic` por categoría vive en `scores.breakdown` (sin columna); los
scores anteriores heredan el `is_synthetic` del score. Verificada sobre PostgreSQL 17 (relleno con datos previos, `alembic
check` sin deriva, `downgrade`/`upgrade`, tests de integración de scoring y correlación).
(7) *Tests.* `test_n_runs_give_the_same_exposure` (3 ejecuciones ⇒ mismo total y mismas contribuciones; falla sin la
deduplicación), T2 reforzado (`scores[0].exposure == scores[1].exposure`), casos de deduplicación, filtro de colector (golden
con una regla modificada y configuración real) y etiquetas en la API.

### ADR-025 — Revisión 1 (lote 3): pivots, entity resolution y correlación (corrige ADR-018, ADR-019 (1) y la definición de features de la Fase 5)
Corrige A1, M1, M6 y T4 de `docs/review/review-fase-1-8.md`.
(1) *Pivots (A1).* Nueva clave `execution.pivot_exclude_domains`: ni esos dominios ni sus subdominios se convierten en targets
hijo (`_pivot` del orquestador). Es la **misma lista** que `entity_resolution.generic_email_providers` (ancla YAML en
`settings.yaml`, una sola fuente): investigar `persona@gmail.com` sigue reportando el finding `domain: gmail.com` (DERIVED) pero ya
no lanza DNS/RDAP/TLS/crt.sh contra `gmail.com` ni puntúa su infraestructura como exposición de la persona.
(2) *Features de ER sin doble conteo (M1).* `string_similarity` es la única que mide la igualdad email-local-part == username;
`cross_reference` pasa a ser **solo** evidencia externa a las cadenas (nombre de persona ≈ display name de un perfil). Esto
**cambia la definición de la Fase 5** (que incluía el handle en `cross_reference`); es la desviación consciente. `source_diversity`
usa las fuentes independientes de los **findings propios** de cada entidad (`entity.finding_ids`), ya no las de sus atributos
(un email enriquecido por dns/gravatar/hibp saturaba el factor) y nunca cuenta lo que tecleó el usuario (ADR-021 (2)).
(3) *Calibrado.* Pesos: `string_similarity 0.45`, `shared_context 0.33`, `source_diversity 0.07`, `cross_reference 0.15` (antes
0.50/0.20/0.15/0.15); `review_threshold` 0.50 → 0.40; `link_threshold` sigue en 0.75. Invariante validada al cargar la
configuración: `string_similarity + source_diversity < link_threshold` (la similitud sola, con cualquier nº de fuentes, nunca
enlaza: máximo 0.52). Resultados: `info@example.org` ↔ `info` sin contexto pasa de 0.80 (enlazaba) a 0.52 (candidato oculto);
con el mismo target (contexto) ≈0.80–0.83 y enlaza; el ejemplo de SPECS §8 (`John Smith`, `john.smith@gmail.com`, `johnsmith`,
`example.com`) sigue produciendo relaciones CORRELATED entre persona, email y usuario (≈0.83) —por compartir target— y ninguna con
el dominio; las mismas cadenas en targets distintos no enlazan. El umbral de revisión baja porque, sin contexto, solo un
parecido casi exacto llega a 0.40 (candidatos ocultos, acotados por `max_candidates_per_entity`).
(4) *Correlación idempotente (M6).* `CorrelationService` compara entidades y relaciones ignorando lo que escribe la Fase 7:
`confidence`, `metadata.confidence_factors` y (relaciones) los `weight` de `evidence`, que son la confidence del finding.
`ConfidenceService` ahora mantiene esos pesos al día, de modo que la siguiente correlación los encuentra iguales. Una segunda
ejecución sobre los mismos findings no reescribe filas ni encola eventos de outbox (restituye ADR-019 (1)); lo que sí cambie
(findings nuevos) se reescribe y la confidence lo recalcula después.
(5) *Test de pipeline con collectors reales (T4).* `tests/unit/services/test_real_collectors_pipeline.py`: `email_basics`,
`dns_records`, `rdap_ip` y `phone_basics` reales sobre un `FakeResolver` y `respx`: email de gmail sin target hijo (y control con
dominio de empresa que sí pivota), el titular de la red de una IP no puntúa como `identity.organization`, 3 ejecuciones ⇒ mismo
total, y un teléfono tecleado no puntúa.
(6) *Pendiente.* Los pesos y umbrales de ER siguen siendo heurísticos; el recalibrado se validó con los casos de SPECS §8 y
`info@`↔`info`, no con datos reales. Las reglas de scoring inalcanzables (ADR-024 (4)) no cambian.

### ADR-026 — Revisión 1 (lote 4): resiliencia y superficie de red (corrige ADR-016 (5)–(6) y ADR-022 en el estado de `RUNNING`)
Corrige M2, M5 y B1–B5 de `docs/review/review-fase-1-8.md`.
(1) *Destinos no públicos (M2).* `app/collectors/netguard.py`: `PublicNetworkGuard.resolve_public(host)` resuelve A/AAAA con el
`DnsResolver` inyectado y rechaza (`NonPublicDestinationError`) si **alguna** dirección no es `is_global` (privadas, loopback,
link-local, CGNAT, reservadas, multicast; también IPv4 embebidas en IPv4-mapped, 6to4 y NAT64) o si el nombre **no resuelve**
(fallo cerrado: `2130706433` o `0x7f.1` no son nombres DNS pero algunas pilas los leen como 127.0.0.1). `http_technologies` valida
la URL inicial **y cada redirección** (`guarded_get`) y `SocketTlsFetcher` valida el host antes del handshake. Ambos se conectan a la
**dirección validada** (con `Host` y SNI originales, así el certificado se sigue verificando contra el nombre): sin segunda
resolución, no hay DNS rebinding. Un proxy por entorno resolvería por su cuenta; no se soporta como control. La validación del target
no cambia (el collector es la autoridad; `Target` ya rechaza `localhost` y enteros). `CollectorDependencies.network_guard` es
inyectable; el predeterminado es estricto. Los fixtures `192.0.2.0/24` etc. **no son globales por definición**: los tests que
necesitan un "sí" usan `tests/fixtures/fake_guard.py` (`PUBLIC_TEST_IP`, una cadena que nunca se contacta).
(2) *Ejecuciones caducadas (M5).* `execution.stale_run_margin_seconds` (120). Un `RUNNING` cuyo `updated_at` supera
`investigation_timeout_seconds + margen` se considera huérfano: `InvestigationService.expire_stale_runs()` lo pasa a `FAILED`
(actualización condicional `WHERE status = RUNNING AND updated_at < corte`, así un orquestador que acaba justo entonces no se
pisa) y audita `investigation.run_expired`. Se invoca (a) desde un job `cron` del worker cada minuto (`expire_stale_runs`) y (b) de
forma perezosa en `request_scan` y `delete`, de modo que el 409 desaparece aunque el cron no corra. `QUEUED` **no caduca**: un job
puede esperar legítimamente tras otros y volver a encolarlo lo ejecutaría dos veces. El `job_timeout` de arq pasa a
`investigation_timeout_seconds + margen/2` (antes la constante 60): arq mata el job siempre antes de que su run se dé por muerto.
Limitación: `updated_at` también lo mueve renombrar la investigación; solo retrasa la detección.
(3) *`retry_on_status` (B1).* `raise_for_status_mapped` lanza `HttpStatusError(status, retry_after)` (subclases que conservan la
taxonomía histórica: 429 `RateLimitedError`, 5xx `TransientCollectorError`, otros 4xx `PermanentCollectorError`) y es el **executor**
quien decide con `retry.retry_on_status` (por collector, fusionable): lo listado se reintenta (429 respeta `Retry-After`), lo demás
falla ya; 429 sin listar sigue reportándose `RATE_LIMITED` pero sin reintento. Al estar en el executor, vale también para los plugins
externos sin tocarlos. `RetryConfig` valida que sean estados 400–599 y que no incluya 404 (es una respuesta, no un error).
(4) *Lectura acotada (B2).* El hook de `build_http_client` ya no hace `aread()` ilimitado: lee en streaming contando bytes
**decodificados** y corta al pasar `http.max_response_bytes`. Una petición puede declarar que lee ella misma el cuerpo
(`extensions={STREAM_BODY: True}`, `read_capped(response, n, truncate=True)`): `http_technologies` descarga como mucho
`max_body_bytes` (64 KiB) en vez de la página entera, y un `Content-Length` enorme ya no la rechaza.
(5) *Errores del input fuera del breaker (B3).* `TargetInputError(PermanentCollectorError)`: URL inválida (`url_analysis`),
destino rechazado, redirección a un esquema no http(s) / demasiadas, "response too large", certificado ilegible. El executor los
reporta `ERROR` sin reintento y **sin `record_failure()`**: cinco URLs malas no abren el circuito para las buenas. Los errores
que delatan a la fuente (respuesta inesperada, 4xx de autenticación) siguen contando.
(6) *Espera del limiter (B4).* El executor espera el token dentro de `asyncio.timeout(timeout_seconds)`: al agotarse devuelve
`RATE_LIMITED` (`rate_limit_wait_exceeded`, sin reintento, sin tocar la fuente) en vez de dormir hasta el timeout de la
investigación. El semáforo de concurrencia ya no envuelve al executor: `run(collector, target, slot)` lo entra solo alrededor de
cada `collect()`, de modo que ni la espera del limiter ni el backoff ocupan un hueco (con `crtsh` a 1/5 s, los demás collectors
seguían bloqueados). Coste: una espera de limiter puede sumar hasta otro `timeout_seconds` por intento.
(7) *Run sin nada que ejecutar (B5).* Dos capas. `request_scan` (con `enabled_collectors`: nombre → tipos que soporta, solo
habilitados) responde **422** (`NothingToRunError`) antes de cambiar nada si los collectores pedidos están deshabilitados o ninguno
soporta un target de la investigación; la auditoría `scan_requested` guarda ahora `previous_status`. El orquestador, por si la
configuración cambia entre la petición y la ejecución, ya no marca `FAILED`: si ningún par (collector, target) aplica no arranca,
restaura el estado previo (el de `previous_status`; sin él, `COMPLETED` si hubo runs y `DRAFT` si no, como al reabrir) y audita
`investigation.run_skipped`. **Cambia un comportamiento documentado**: antes "sin collectores aplicables ⇒ `FAILED`"; `compute_final_status`
no cambia (sigue `FAILED` cuando se ejecutó algo y nada tuvo éxito).
(8) *Pendiente.* Un job `cron` por worker ejecuta `expire_stale_runs` a la vez en todos los workers: es seguro (condicional) pero
redundante. El umbral de caducidad y las esperas son heurísticos y no se han medido con cargas reales.

### ADR-027 — Revisión 1 (lote 5): deuda y coherencia (cierra las desviaciones no justificadas del §4 de la revisión)
Corrige M4, T3 y B7–B9, B11, B12 de `docs/review/review-fase-1-8.md`, más dos decisiones de la tabla de desviaciones.
(1) *Borrar un target borra sus datos (M4).* **Decisión: cascada**, no "retirada lógica". Un finding sin target no tiene
significado (el persister exige que el target exista), así que seguir puntuando datos de un target que el usuario quitó es un
error, no un estado. `InvestigationService.remove_target` borra el target, sus hijos pivot (un hijo solo nace bajo un padre), sus
runs, sus findings y la evidencia que solo ellos usaban; después `AnalysisPipeline` (correlación → confidence → Exposure, mismo
orden y reglas que el orquestador) recalcula lo derivado. Para que "recalcular" signifique algo, **`CorrelationService` ahora
retracta las entidades que ningún finding produce** (antes solo retractaba `POSSIBLY_SAME_AS`): borra la fila (las relaciones y
conflictos caen en cascada) y encola la operación nueva `delete_entity` del outbox, que el sync aplica por estado (si la fila ya no
existe, `DETACH DELETE` del nodo; `GraphStore.delete_entities`). Los scores anteriores se conservan como histórico (sus
contribuciones pierden el `finding_id`, FK `SET NULL`). Se rechaza con 409 mientras la investigación corre. Límite: si dos
targets raíz reportan el mismo dominio, el pivot hijo cuelga solo del primero; quitar ese primero borra los datos del hijo y un
nuevo escaneo lo recrea bajo el otro. **Migración `0007`**: `findings.target_id` y `targets.parent_target_id` pasan a
`ON DELETE CASCADE` (la base lo garantiza aunque alguien borre filas a mano) y se **eliminan** los findings con `target_id` NULL
—por construcción restos de targets ya quitados— y la evidencia que nadie referencia. No es reversible en datos (el downgrade solo
restaura las FK); las entidades derivadas de esos restos se retractan en la siguiente correlación.
(2) *Capas (B7).* Las excepciones de servicio viven en `app/domain/errors.py` (antes `app/services/errors.py`): `scoring`, `graph`
y los servicios las usan sin importar hacia arriba, y se cierra la decisión abierta de ADR-021. `api/v1/health.py` ya no importa
`neo4j`: pregunta a `app.graph.driver.graph_reachable` (ADR-004: el driver solo se toca en `app/graph`).
(3) *Literales a YAML (B8).* `max_redirects`, `max_body_bytes`, `max_results`, `port` y `old_breach_years` se leen con
`required_int` (falla con `CollectorContractError` si falta, sin valor de reserva en el código); `http_technologies` los declara en
`collectors.yaml`. `MAX_TRACKED_KEYS` pasa a `security.api_rate_limit_max_tracked_keys`. Quedan como opciones con valor por defecto
las que no son límites (URLs de API, `include_profile_fields`, ruta de la base GeoIP).
(4) *Rate limit por IP antes de validar la credencial (B9).* Además del cubo por credencial (120/min), toda petición con credencial
cuenta en un cubo por IP (`security.api_ip_rate_limit_per_minute`, 1200: múltiplo del anterior porque una IP puede ser un NAT). Un
cliente que inventa una cookie por petición ya no recibe presupuesto (ni entrada en la tabla) nuevo cada vez: se acaba el de su IP.
Sin credencial se sigue contando por IP con el límite normal.
(5) *`derived_from` verificable (B11).* `Collector.validate_output` exige que cada `derived_from` apunte a un finding de la misma
salida (un collector no conoce otros), y `FindingPersister` comprueba además que exista en el lote o ya esté guardado **en la misma
investigación** (`MissingFindingError`, 422); una referencia a otra investigación se rechaza. Regla 8 (procedencia rastreable).
(6) *Dueño de un duplicado (B12).* `duplicate(..., owner_id=)`: la copia es de quien la pide (la API pasa `user.id`), no del dueño
del original; un admin que duplica el caso de un analista ya no se lo "regala" y el analista no ve la copia.
(7) *CI y paridad con Neo4j (T3).* `.github/workflows/ci.yml`: job `unit` (los gates de `scripts/check.sh`), job `services` con
PostgreSQL 17, Redis 7 y Neo4j 5 donde la suite entera corre sin saltos (los tests `integration` y la variante `neo4j` de los
tests de grafo parametrizados) y comprueba que no se salte ninguna, y job `frontend` (`npm run build`). Con los tres servicios
reales en local: 1011 passed, 0 skipped. La paridad se amplía con `delete_entities`. Las contraseñas del workflow son de
contenedores efímeros de un solo job.
(8) *API honesta (§4).* `POST /collectors/{name}/run`: el OpenAPI dice que `target_id` identifica la **investigación** y que el run
cubre todos los targets que el collector soporta (también en la descripción del campo), y qué significan el 422 y el 409; se
mantiene el comportamiento (ADR-022) en lugar de ampliar `JobQueue` con `target_ids`, para no cambiar el contrato del job.
(9) *Alcance del rol `viewer` (§4): decisión provisional, a confirmar por producto.* Se **mantiene** que `viewer` lee todas las
investigaciones (incluida la evidencia en bruto de `GET /evidence/{id}`) porque es el rol de auditoría/revisión y no existe
compartición por investigación que permita otra cosa; ahora está **dicho** en la descripción del OpenAPI (roles) y aquí, en vez
de ser un efecto lateral. Reducirlo exigiría un modelo de compartición (investigación ↔ usuarios), que no está en el alcance. Si
producto prefiere otra cosa, es el único punto de este lote que cambia comportamiento de acceso.
(10) *Pendiente.* La caducidad (`ADR-026`) y el rate limit por IP siguen sin medirse con carga real; `OSINT_SECRET_KEY` sin uso y
`/metrics` sin autenticación (ADR-022) siguen para la Fase 13.

### ADR-028 — Fase 9a: frontend base (shell, auth, flujo simple, progreso, resumen y findings)
(1) *Estructura.* `services/http.ts` es el único sitio con `fetch` (regla ESLint `no-restricted-globals`; tampoco se permite
`dangerouslySetInnerHTML`). Añade `X-CSRF-Token` solo en POST/PUT/PATCH/DELETE: el token sale del login (en memoria) y, tras
recargar la página, de la cookie legible `osint_session_csrf`; nada se guarda en `localStorage`. Un 401 llama al manejador de
sesión caducada (limpia la caché y va a `/login`), salvo en `/auth/login` y `/auth/me`, donde el 401 es una respuesta normal.
Todo `Problem` (RFC 9457) pasa a `ApiError` tipado. Textos en `src/i18n/en.ts`; constantes que reflejan el YAML en `src/config.ts`.
(2) *Progreso.* `useProgress` hace polling con `refetchInterval` condicional (solo `queued|running` o sin datos): se detiene al
terminar, al desmontar y al cambiar de investigación (la clave de la query incluye el id). `COMPLETED_WITH_WARNINGS` avisa con los
collectors fallidos sin ocultar resultados. Los conteos del resumen llevan el estado en su clave, así que se recalculan al acabar.
(3) *Flujo simple.* `detectTargetType` autodetecta y el tipo sigue siendo editable (organización nunca se adivina). Orden en
el START: investigación (nombre = el valor, ≤200) → target → scan; si el target o el scan fallan se borra la investigación vacía.
(4) *Procedencia.* `ProvenanceBadge`: OBSERVED «Observado», DERIVED «Derivado», INFERRED/CORRELATED «Inferencia» (outline naranja +
tooltip). Los textos están en inglés (Observed / Derived / Inference) porque el i18n completo queda fuera de alcance.
(5) *Toolchain (TypeScript 7).* `typescript@7` no expone la API JS: (a) `openapi-typescript` no arranca, por eso `npm run gen:api` lo
ejecuta con `npx -p typescript@5.9.3 -p openapi-typescript@7.13.0` (el fichero generado se commitea); (b) `typescript-eslint` aborta con
TS 7, así que `npm run lint` precarga `scripts/ts6-for-eslint.cjs`, que redirige `require("typescript")` a `@typescript/typescript6`
(solo en el proceso de lint) y `overrides` en `package.json` evita el conflicto de peers. Retirar ambos apaños cuando
typescript-eslint soporte TS ≥ 7.1. MSW 3 usa `onUnhandledFrame` (no `onUnhandledRequest`).
(6) *Trampa de Windows.* Vitest falla con «failed to find the runner» si el cwd usa la unidad en minúscula (`c:\…`): duplica el
módulo `vitest`. Ejecutar `npm test` desde un shell cuyo cwd sea `C:\…` (PowerShell lo normaliza; Git Bash con `cd /c/...` no basta
en algunos casos).

**Desviaciones respecto a `phase-09a.md`** (las marcadas ⚠ contradicen directamente lo planeado):
- ⚠ `openapi-typescript` **no** es `devDependency` (ver (5)): `gen:api` lo descarga con `npx` en cada ejecución (necesita red).
- ⚠ `FindingsTable`: la API no tiene parámetro de ordenación, así que «ordenar» reordena **solo la página cargada**, no el conjunto.
- ⚠ `FindingsTableProps.initialFilters.provenance` es un array (firma de la fase) pero `GET /findings` acepta **un único** valor: se
  aplica solo el primero y el selector de la UI es de valor único.
- ⚠ `DemoBanner` se muestra solo por `is_synthetic` (investigación o `/progress`): la API no expone ningún otro indicador de «modo
  demo» y no se añadió endpoint. Es fijo (`position: sticky`) dentro de la página de investigación, no en el layout global.
- ⚠ `progress_poll_interval_seconds` no se lee de la configuración: el frontend no puede leer el YAML y no hay endpoint de ajustes;
  el 2 s vive duplicado en `src/config.ts` (`PROGRESS_POLL_INTERVAL_MS`).
- ⚠ Se **eliminaron** los restos de la Fase 1 (`services/api.ts`, `types/api.ts`, `hooks/useHealth.ts`, `components/BackendStatus.tsx`,
  `pages/HomePage.tsx`): ya no se usan y rompían la regla «un único cliente HTTP»; se pierde el indicador «Backend online».
- `useProgress` devuelve además `isSynthetic`, `total`, `finished`, `error` e `isLoading` (aditivo sobre la firma de la fase).
- Archivos extra no listados: `src/config.ts`, `src/i18n/en.ts`, `src/types/index.ts`, `src/test/{server.ts,utils.tsx}`,
  `scripts/ts6-for-eslint.cjs`; `package.json` añade `@testing-library/jest-dom`, `@testing-library/dom`, `@eslint/js`, `globals`,
  `eslint-plugin-react-hooks`, `postcss-simple-vars`, `@typescript/typescript6`.
- «Fuentes» del resumen = `source` de los collectors con estado `success` y findings > 0 (cruzado con `GET /collectors`);
  entidades y relaciones se cuentan con el `total` de una página de 1 elemento. Las pestañas de la 9b no se enlazan: sus rutas existen
  con un marcador «próximamente» (igual que `/settings/collectors`).
- Accesibilidad verificada con consultas por rol (cabeceras de tabla, `label`, `aria-sort`); el **foco visible** depende del anillo por
  defecto de Mantine y no es comprobable en jsdom.
- **Verificación con la pila real (2026-11-24, Docker: PostgreSQL 17, Redis 7, Neo4j 5).** `alembic upgrade head`, API + worker arq +
  `npm run dev` y un navegador real (Edge vía Playwright, fuera del repo): redirección a `/login`, login, autodetección «domain»,
  START con `example.com` (único objetivo, reservado por IANA; el modo demo aún no existe, así que los collectors consultaron las
  fuentes públicas reales), progreso hasta COMPLETED, resumen (score 9/100, confianza 80 %, 81 findings, 64 entidades, 69 relaciones,
  5 fuentes), tabla con orden y paginación, listado, logout y rutas protegidas. Un POST con cookie y sin `X-CSRF-Token` da 403, con él
  pasa. Los 401 y 404 en consola del navegador son los esperados (`/auth/me` sin sesión, score aún sin calcular). `scripts/check.sh`
  completo en verde (968 tests + 43 de integración con `OSINT_TEST_*`, ruff, black, mypy, lint, typecheck, Vitest, build).
- *Hallazgos de la verificación real* (corregidos): `/progress` devuelve **una fila por (collector, target)** y los pivotes de IP
  repiten collectors (`cymru_asn` ×4, `rdap_ip` ×4), así que la lista los mostraba duplicados: ahora se agrupa por collector (gana el
  estado menos terminado; suma de findings). La pestaña «Analyzed» pasó a «Summary» (chocaba con la etiqueta «Analyzed:» del objetivo).
- *Hallazgos pendientes (no son del frontend):* (a) los pivotes producen findings duplicados en la tabla (`AS13335` ×4, mismo valor y
  fuente por target distinto); conviene deduplicar por `normalized_value` + fuente en API o ER; (b) sin parámetro `sort` en
  `GET /findings`, ordenar por «Confidence» con 81 resultados solo ordena 25 y resulta engañoso: lo correcto es añadir `sort` al
  endpoint (cambio de API, fuera de 9a); (c) `crtsh` aportó 55 de 81 findings y hará que el grafo de la 9b necesite límites.
- El bundle supera 500 kB (aviso de Vite); la 9b añadirá Cytoscape: conviene `React.lazy` por ruta entonces.

### ADR-029 — Revisión 2: Exposure Score normalizado por cobertura (amplía ADR-008; sustituye a ADR-024 (4); amplía ADR-021 (1), (4) y (6))
**Estado:** aceptado; implementado el 2026-11-28 (lote 1, backend; lote 2, frontend y documentación)
(plan: `docs/phases/revision-02.md`; desviaciones al final del ADR). Decidido el 2026-11-28.
(1) *Motivo.* Con los collectors incorporados no se puede alcanzar `contact.*` ni `identity.person_name` (ADR-024 (4)). Además, un
collector que no funcionó (sin clave, timeout…) deja su categoría en 0. Una puntuación sobre 100 fijo confunde "no medido" con "sin
exposición". Por eso la puntuación que se presenta se normaliza respecto a lo que **se pudo medir** en esa investigación y siempre va
acompañada de su cobertura y de la versión de la escala.
(2) *Multiplicadores de procedencia a 1.* `exposure.provenance_multipliers` pasa a 1,0 para las cuatro procedencias en
`config/scoring.yaml`. El mecanismo se mantiene en el código y en la copia congelada de los golden (0,9 / 0,6 / 0,4), así que
recuperarlo es solo cuestión de configuración. Las inferencias siguen frenadas por `confidence.provenance_caps` (0,80 / 0,60) y se
siguen rotulando como inferencia (`is_inference`, regla 3). Los tests que afirman algo sobre los multiplicadores **de la configuración
real** se desactivan con `pytest.mark.skip(reason="multiplicadores de procedencia a 1 (ADR-029)")`. `min_confidence: 0.20` se mantiene,
de momento (está pendiente de revisar si baja a 0). "Aportado por el usuario" **no** es una procedencia: es la marca `metadata.origin =
"user_seed"`, independiente de `ProvenanceKind`. Esos findings no puntúan, sea cual sea su procedencia.
(3) *Tipos descubribles.* `Collector.data_types` ya declara lo que emite cada collector y `validate_output` rechaza cualquier otro tipo,
así que un collector no puede emitir un tipo no declarado. Se añade el `ClassVar` opcional `echo_types: frozenset[FindingType] =
frozenset()` (subconjunto de `data_types`, validado en `metadata()`): son los tipos que ese collector emite **siempre** como eco de la
entrada. `discoverable_types = data_types − echo_types`. La regla se aplica **por tipo, no por collector**: un tipo que a veces aporta
algo más que la entrada cuenta como descubrimiento y, en caso de duda, no se declara como eco (cuenta). Collectors incorporados:
`seed_pivot` declara como eco todos sus tipos, `phone_basics` declara `{phone}` y `url_analysis` declara `{ip_address}` (la IP literal
de la URL). Un plugin externo que no declare `echo_types` sigue siendo válido: todos sus tipos cuentan.
(4) *Collectors activos (por investigación).* Un collector está activo en una investigación si **alguno** de sus `collector_runs`
terminó en `SUCCESS`, en cualquier ejecución y para cualquier target, porque los findings se acumulan entre ejecuciones (Fase 3).
`SKIPPED` (por ejemplo, HIBP sin clave), `ERROR`, `TIMEOUT`, `RATE_LIMITED` y `CIRCUIT_OPEN` no lo activan. La **correlación** está
activa si `CorrelationService` terminó al menos una vez sin error en la investigación (existe el evento de auditoría `correlation.run`).
Los tipos de cada collector salen del registro cargado (incorporados y plugins). Si un collector con runs `SUCCESS` ya no está
registrado, no aporta tipos: se registra un aviso y lo cubre la regla de unión de (5).
(5) *Regla alcanzable.* Una regla de findings es alcanzable si algún collector activo tiene un tipo descubrible en sus `finding_types` y,
cuando la regla tiene filtro `collectors:`, ese collector está en él. Una regla de relaciones (`correlation.*`) es alcanzable si la
correlación está activa. **Unión:** también es alcanzable toda regla que tenga al menos una contribución en el cálculo. Por
construcción, ninguna categoría supera su máximo alcanzable y la puntuación normalizada nunca pasa de 100. `metadata_equals` no afecta
al alcance (es el mejor caso: el collector *puede* producir el dato).
(6) *Máximo alcanzable, cobertura y estado.* `máx_regla = points × max_occurrences`; `alcanzable_categoría = min(max_points, Σ máx_regla
de las reglas alcanzables)`; `máximo_alcanzable = Σ categorías`; `coverage = máximo_alcanzable / total_max`; por categoría,
`coverage = alcanzable / max_points`. Todo se calcula con **aritmética exacta** (`fractions.Fraction(str(x))` a partir de los valores de
la configuración) y se compara **por igualdad exacta**: `complete` si `alcanzable == max_points`, `not_evaluated` si `== 0` y
`partial` en otro caso. Solo al guardar se convierte a float. *Consecuencias:* "complete" significa que se puede alcanzar el máximo de la
categoría, no que se puedan alcanzar todas sus reglas (infraestructura suma 13 en reglas frente a un tope de 10). 19,5 de 20 ya es
`partial`: el porcentaje lo matiza en la UI.
(7) *Normalización.* `normalized_total = total / máximo_alcanzable × 100`, donde `total` es la puntuación bruta y conserva su
significado. Por categoría, `normalized = score / alcanzable` (`None` si `not_evaluated`). **Si `máximo_alcanzable == 0` no se crea
`Score`** (ya ocurría sin ningún collector con éxito, ADR-021 (1)): se registra `exposure_not_attainable` y la investigación no cambia
de estado.
(8) *Fecha de referencia única.* El orquestador y `AnalysisPipeline` toman **un** instante `reference_at` y se lo pasan a
`ConfidenceService.run` (frescura) y a `ExposureService.run`. Se guarda en el `Score`. Antes cada servicio leía su propio reloj y la
fecha usada se perdía.
(9) *Instantánea suficiente.* La confianza de un finding se sobrescribe en cada cálculo y las relaciones pueden retractarse (FK `SET
NULL`). Por eso cada contribución guarda en `score_contributions.snapshot` (JSON): `confidence`, el `ConfidenceBreakdown` completo, el
`multiplier`, el tipo de finding o relación, el `normalized_value` y el sujeto de la exposición. `scores.breakdown` añade, por categoría,
`attainable_max`, `coverage`, `coverage_status` y `normalized`, y por regla, `attainable` y `rule_max`. También añade
`active_collectors` (nombre → tipos descubribles, ordenados), `correlation_active`, `extra_attainable_rules` (las que solo entran por la
unión de (5)) y `formula_version`. Con eso cualquier `Score` se explica y se recalcula sin depender del estado actual de la base.
(10) *Versión de la escala.* `scale_version = sha256` del JSON canónico de `{formula_version, parámetros de scoring, active_collectors,
correlation_active, extra_attainable_rules}`. *Canónico* significa que el hash se calcula sobre la configuración **ya validada**
(`ScoringConfig.model_dump(mode="json")`), con todos los números como float (`1` ≡ `1.0`, los booleanos no se tocan) y serializada con
`json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`. Los comentarios, los espacios y el orden de las claves del
YAML no la cambian. Se **excluyen** los textos y lo que no afecta al número: `label`, `description`, `explanation` y la sección
`severity`. `FORMULA_VERSION = 2` es una constante de `app/scoring/exposure.py` (es la versión del código, no un peso; la 1 es la
fórmula sin normalizar). `scoring_hash` (bytes del YAML) se mantiene sin cambios y en columna propia. Dos puntuaciones solo son
comparables si comparten `scale_version`.
(11) *Persistencia (migración `0008`).* `scores` gana `normalized_total`, `attainable_max`, `coverage`, `scale_version` (String 64) y
`reference_at`, todas nullable, con checks `normalized_total ∈ [0,100]` y `coverage ∈ [0,1]`. `score_contributions` gana `snapshot`
(JSON nullable). Los scores anteriores **no se recalculan**: quedan con esas columnas a NULL y la API los marca como escala anterior.
(12) *Dominio y API.* Nuevo `CoverageStatus(StrEnum)`: `complete | partial | not_evaluated`. `CategoryScore` gana `attainable_max`,
`coverage`, `coverage_status` y `normalized: float | None`. `ExposureScore` gana `normalized_total`, `attainable_max`, `coverage`,
`scale_version` y `reference_at`, que solo son `None` en un histórico de antes de esta revisión. Los DTO (`ExposureScoreRead`,
`CategoryScoreRead`, `ScoreHistoryItem`) los exponen igual, y `ContributionRead` gana `confidence`. Se mantienen `total` (bruta),
`score` por categoría (bruta saturada) y `Score.confidence` (ADR-021 (4)). Se descartó el centinela `-1`: rompe medias, ordenaciones y
validaciones `ge=0` y cuesta lo mismo que `None`, porque las categorías viven en el JSON `breakdown` y no necesitan columna.
(13) *Efecto con la configuración actual.* Con todos los collectors en `SUCCESS` el máximo es **83** (identidad 18/20, sin
`person_name`; contacto 0/15, no evaluada; el resto completas). Sin clave de HIBP: credenciales no evaluada e histórico 5/10, máximo 53.
Una investigación de un dominio (sin targets email/username) se normaliza sobre ≈32: identidad 12, infraestructura 10, histórico 5,
correlación 5. La puntuación expresa la exposición **sobre lo que se pudo medir para ese tipo de objetivo**, y la cobertura lo dice.
*Descartado:* cobertura calculada a nivel de sistema (un HIBP sin clave contaría las credenciales como medidas y darían 0); margen de
tolerancia en la comparación (otro umbral arbitrario que habría que configurar y versionar); hash de los bytes del YAML como versión de
la escala (un comentario la cambiaría).
(14) *Decisión del paso 6 (histórico en el dominio).* En `CategoryScore` son opcionales `attainable_max`, `coverage`,
`coverage_status` y `normalized`, y solo pueden faltar todos a la vez (categoría "legacy"). `ExposureScore` valida que, si
`scale_version is None`, faltan todos sus campos de ADR-029 y todas sus categorías son legacy; y que, si no, están todos y ninguna
categoría es legacy. `normalized is None` ⇔ `not_evaluated` se valida en cada categoría. Así el histórico se lee con el mismo tipo,
sin un DTO aparte, y un score nuevo no puede quedar a medias.
*Desviaciones del lote 1 (backend)* (⚠ = contradice el texto anterior):
- ⚠ (3) **`url_analysis` no declara `echo_types`.** Solo la IP de una URL con IP literal es eco (lleva `origin = user_seed`); con un
  nombre de host, `url_analysis` resuelve A/AAAA y emite IPs `OBSERVED` descubiertas. Por la propia regla de (3) ("un tipo que a veces
  aporta algo más que la entrada cuenta"), `ip_address` cuenta. No cambia el 83 (dns_records ya alcanza la regla); sí permite medir
  `infrastructure.ip_address` en una investigación de solo URL.
- (5) Para que "nunca pasa de 100" sea cierto por construcción, `exposure.provenance_multipliers` se valida ahora en [0, 1] (con un
  multiplicador > 1 una regla superaría `points × max_occurrences`). Además, `normalized` y `normalized_total` se acotan a 1 y 100
  solo para absorber el redondeo de float.
- (6)–(9) El dominio gana dos modelos para llevar al `breakdown` lo que pide (9): `CategoryScore.rules: list[RuleCoverage]`
  (`rule_id`, `attainable`, `rule_max`) y `ExposureScore.scale_basis: ScaleBasis` (`formula_version`, `active_collectors`,
  `correlation_active`, `extra_attainable_rules`), que el mapper vuelca en la raíz del JSON. `records.Score` (historial) gana las
  cinco columnas nullable de `scores`. La instantánea guarda `subject` como `tipo:valor` (relation hint), `target:<uuid>` o
  `<entidad> -> <entidad>` (relaciones), y `breakdown` es `None` si no había desglose guardado.
- (4) `CORRELATION_RUN_ACTION` se define en `app/domain/records.py` (scoring no puede importar de services) y
  `app.services.correlation` lo reexporta. `Capabilities` vive en `app/scoring/attainable.py` (evita un import circular) y
  `app.scoring.exposure` lo reexporta. `ExposureService` recibe `discoverable` como argumento con nombre obligatorio.
- (10) `ExposureCalculator` gana `scale_params` (los parámetros canónicos del `ScoringConfig` completo, que pasa el servicio); si se
  construye solo con un `ExposureConfig` (tests), se usa solo la sección `exposure`. `compute` gana además `breakdowns` (desglose de
  confianza por finding, para la instantánea). El `version:` de `scoring.yaml` es un número y entra en el hash; los collectors
  activos sin tipos descubribles (`seed_pivot: []`) también, tal como dice (9).
- (8) `ConfidenceService` crea un calculador por ejecución con el instante fijado: la frescura usa un único instante también cuando no
  llega `reference_at` (antes se leía el reloj en cada finding). `AnalysisPipeline` gana un `clock` (por defecto, UTC actual).
- (2) Ningún test con la configuración real afirmaba el efecto de los multiplicadores (todos usaban OBSERVED o la copia golden), así que
  no hubo que desactivar ninguno. Se añade un test que fija los multiplicadores reales a 1,0.
- (13) Medido con la configuración real: una investigación de dominio (sus collectors y los de las IPs a las que pivota) se normaliza
  sobre **32** exactos. Con el arnés de la API (un collector que solo emite `domain`, más la correlación) la cobertura es 0,05.
- Verificación: `scripts/check.sh` en verde (1007 tests de backend, 43 saltados; 60 de Vitest; build). Integración con PostgreSQL 17
  real (`osint_test`): 9 en verde, con `downgrade 0007` / `upgrade` / `alembic check` sin deriva. No se ejecutaron los de Neo4j ni los
  de Redis (no cambian en esta revisión).

*Lote 2 (frontend y documentación)* (⚠ = contradice el texto anterior o el del plan):
- El resumen muestra `normalized_total` sobre 100 (es un porcentaje por definición, no `total_max`) con «Coverage NN %»; un score
  de escala anterior muestra `total`/`total_max`, el anillo en gris y «Previous scale, no coverage». `ScoreGauge` gana las props
  `coverage` (obligatoria, `null` = escala anterior) y `scaleVersion`.
- ⚠ (plan, paso 9) Además de explicar la cobertura, el tooltip muestra la versión de la escala abreviada (8 caracteres): el paso 11
  pide verla y el paso 9 no decía dónde.
- La cobertura global no se desglosa por categoría en la 9a: queda para la 9b (`docs/phases/phase-09b.md`, actualizado).
- (13) Los valores fijados por los tests coinciden con el texto: 83 (todo en éxito), 53 (sin HIBP), 32 (dominio) y cobertura 0,05
  en el arnés de la API.
- **Verificación con la pila real (2026-11-28, Docker: PostgreSQL 17 y Redis 7), sobre una copia de la base de desarrollo** (borrada
  después) y sin Neo4j (`NEO4J_URI` a un puerto cerrado): API + worker arq + `npm run dev` + Edge vía Playwright. Un escaneo nuevo de
  `example.com` muestra 28/100 con cobertura 32 % (bruto 8,86 sobre 32 alcanzables), `scale_version` `b2fcedbc…`, y contacto,
  credenciales y social como `not_evaluated` con `normalized: null`. Un score del 2026-11-24 aparece como escala anterior (9/100,
  sin cobertura, `is_legacy_scale: true`).
  Cierre: `scripts/check.sh` en verde (1007 tests de backend, 43 saltados; 62 de Vitest; build), integración con PostgreSQL 17
  (`osint_test`) y Redis 7 reales: 14 en verde y 29 de Neo4j sin ejecutar; `alembic check` sin deriva.
- *Hallazgo de la verificación real* (anterior a esta revisión, corregido): la lista «Analyzed» del resumen no se refrescaba al
  terminar el escaneo y los targets creados por pivote solo aparecían al recargar. `InvestigationPage` invalida ahora también
  la consulta de targets.

## Anexo A — Detalles de referencia

### A.1 Reglas de provenance (impuestas por `app/domain/finding.py`)
| Kind | Quién lo emite | Requisito | Tope de confidence (`scoring.yaml`) |
|---|---|---|---|
| OBSERVED | collectors | `evidence_id`, sin `derived_from` | 1.00 |
| DERIVED | collectors / normalizers | `evidence_id` o `derived_from` | 0.95 |
| CORRELATED | CorrelationEngine | `derived_from` no vacío | 0.80 |
| INFERRED | analyzers | `derived_from` no vacío | 0.60 |

UI e informes muestran siempre el kind; INFERRED/CORRELATED se rotulan "inferencia", nunca "hecho".

### A.2 Confidence (ADR-007)
- `source_reliability`: `confidence.source_reliability[Finding.source]` o `default`.
- `evidence_quality`: `confidence.evidence_quality[Evidence.kind]`, `none` si no hay evidencia.
- `entity_match`: 1.0 para OBSERVED/DERIVED; score de ER para CORRELATED/INFERRED.
- `corroboration`: `min(1, fuentes_independientes / corroboration.saturation_sources)`.
- `freshness`: `0.5 ** (edad_días / half_life_days[type] | default_half_life_days)`.
Se guarda `confidence_factors` (JSON) junto al finding para el tooltip "por qué esta confianza".

### A.3 Exposure Score (ADR-008, ADR-024, ADR-029)
Por categoría y regla: filtrar findings (`finding_types` + `metadata_equals` + `collectors`, sin
`user_seed`, confidence ≥ `min_confidence`) o relaciones (`relationship_types`); deduplicar por
exposición; ordenar por aportación, tomar `max_occurrences`; `categoría = min(max_points, Σ)`;
`total (bruto) = Σ categorías`. Máximo alcanzable (aritmética exacta): `regla = points ×
max_occurrences` si es alcanzable; `categoría_alc = min(max_points, Σ reglas alcanzables)`;
`máximo_alcanzable = Σ categoría_alc`. `normalized_total = total / máximo_alcanzable × 100`;
`coverage = máximo_alcanzable / total_max`; por categoría `normalized = score / categoría_alc`
(`None` si `categoría_alc == 0`) y `coverage_status ∈ {complete, partial, not_evaluated}`. Sin nada
alcanzable no se crea `Score`. Cada aportación → `score_contributions(score_id, category, rule_id,
finding_id | relationship_id, points, explanation, provenance_kind, snapshot)`.

### A.4 Entity resolution (ADR-006)
Blocking: email → local-part; username → minúsculas sin `._-`; persona → inicial + apellido.
`score = Σ feature_weights[f] × f`; ≥ `link_threshold` enlaza, [`review_threshold`, `link_threshold`)
queda como candidato oculto, por debajo se descarta. Máximo `max_candidates_per_entity` por entidad.

### A.5 Mapeo FindingType → EntityType (Fases 5/6)
domain/mx_record/ns_record/reverse_dns → `domain` (o `subdomain` si no es dominio registrable);
subdomain → `subdomain`; ip_address → `ip_address`; email → `email`; username/account_presence →
`username`; phone → `phone`; url → `url`; certificate → `certificate`; autonomous_system →
`autonomous_system`; person_name → `person`; organization → `organization`. El resto (spf_policy,
dmarc_policy, txt_record, geolocation, technology, breach_exposure, *_registration, *_metadata,
email_validation, gravatar_profile, tld) son **atributos** de la entidad sujeto, no nodos.

## 3. Riesgos conocidos
- Docker no está disponible en todas las máquinas de desarrollo ⇒ los tests de integración se saltan sin él.
- WeasyPrint necesita Pango (suele faltar en Windows) ⇒ el test de PDF se salta si no se puede importar.
- Términos de servicio de crt.sh, GitHub, GitLab, Gravatar o HIBP pueden cambiar: límites conservadores
  en `collectors.yaml` y `terms_url` documentado en cada `Source`.
- Falsos positivos en ER ⇒ nunca fusionar personas/usernames; tope de confianza para CORRELATED.
- Toolchain muy reciente (TypeScript 7, Vite 8, SQLAlchemy 2.1, pytest-asyncio 1.x): si un plugin
  no es compatible, fijar versión y anotarlo aquí.
