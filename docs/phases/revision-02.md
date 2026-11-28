# Revisión 2: Exposure Score normalizado por cobertura

## Objetivo
Presentar el Exposure Score normalizado respecto al máximo alcanzable con los collectors que funcionaron en cada
investigación, junto con la cobertura (global y por categoría) y una versión de la escala canónica. Las categorías
sin nada alcanzable se muestran como "no evaluadas" y no como 0. Cada Score queda reproducible gracias a una
instantánea suficiente. Todas las decisiones están en **ADR-029** (`docs/architecture.md`): este documento solo
ordena su implementación. Se hace **antes de la Fase 9b**, para que la 9b ya muestre la cobertura y las categorías
no evaluadas.

## Dependencias (contratos que usa)
- ADR-008, ADR-021 (1)(4)(5)(6), ADR-024 (1)–(4), ADR-027 (1) y ADR-029 completo.
- `Collector.data_types` + `validate_output` (`app/collectors/base.py`); `CollectorRegistry` (`app/collectors/registry.py`).
- `CollectorRunRepository.list_by_investigation`, `AuditRepository.latest_by_action` y `CORRELATION_RUN_ACTION`.
- `ConfidenceService` / `ExposureService` (`app/scoring/`), `AnalysisPipeline` (`app/services/analysis.py`), `Orchestrator._score`.
- Composición: `app/api/deps.py` (l. ~135) y `app/workers/settings.py` (l. ~84).

## Rama y lotes
Rama `revision-2-exposure` desde `fase-9a`. Son dos lotes, cada uno con un commit en verde:
- **Lote 1 (backend, pasos 1–8):** `Revisión 2: exposure normalizado por cobertura (lote 1, backend)`.
- **Lote 2 (frontend y documentación, pasos 9–11):** `Revisión 2: exposure normalizado por cobertura (lote 2, frontend y docs)`.

## Pasos

### 0. Línea base
`scripts/check.sh` en verde antes de tocar nada (CLAUDE.md, protocolo 2). Anotar el número de tests.

### 1. Configuración y tests de multiplicadores (ADR-029 (2))
- `config/scoring.yaml`: `provenance_multipliers` a 1.0 para las cuatro procedencias. Actualizar la cabecera: el bloque
  "Reserved rules" pasa a remitir a ADR-029 (las reglas reservadas ya no bajan la escala, bajan la cobertura).
- **No tocar** `tests/unit/scoring/golden/scoring.yaml`: los golden siguen probando el mecanismo.
- Localizar los tests que usan la **configuración real** (`app_config`, `load_config(...)` sobre `config/`) y suponen
  multiplicadores distintos de 1: como mínimo, revisar `test_exposure.py::test_the_real_config_*`,
  `tests/unit/services/test_scoring_pipeline.py` y `test_real_collectors_pipeline.py`. Hay dos casos:
  - Si el test **afirma** el efecto del multiplicador: `@pytest.mark.skip(reason="multiplicadores de procedencia a 1 (ADR-029)")`.
  - Si solo cambia un valor esperado como efecto colateral: recalcular el valor y comentar por qué.

### 2. Contrato de collectors (ADR-029 (3))
- `app/collectors/base.py`: `echo_types: ClassVar[frozenset[FindingType]] = frozenset()`; `CollectorMetadata` gana
  `echo_types` y la propiedad `discoverable_types`. `metadata()` valida que `echo_types ⊆ data_types` (si no, `CollectorContractError`).
- Declarar: `seed_pivot.echo_types = data_types`, `phone_basics.echo_types = {PHONE}`, `url_analysis.echo_types = {IP_ADDRESS}`.
- `CollectorRegistry.discoverable_types() -> dict[str, frozenset[FindingType]]` (nombre → tipos descubribles).
- `collectors/README.md`: documentar `echo_types` (opcional; en caso de duda no declarar).
- Tests (`tests/unit/collectors/`):
  - echo ⊄ data ⇒ error;
  - valor por defecto vacío;
  - tabla esperada de tipos descubribles de los incorporados (un test "snapshot" que obligue a revisar al añadir un collector);
  - cada finding de un tipo de `echo_types` que emiten `seed_pivot`, `phone_basics` y `url_analysis` lleva `origin == user_seed`.

### 3. Dominio y versión de escala (ADR-029 (10), (12))
- `app/domain/enums.py`: `CoverageStatus(StrEnum)` con `complete | partial | not_evaluated`.
- `app/domain/score.py`:
  - `CategoryScore` gana `attainable_max: float`, `coverage: float`, `coverage_status: CoverageStatus` y `normalized: float | None`.
  - `ExposureScore` gana `normalized_total`, `attainable_max`, `coverage`, `scale_version` y `reference_at`, nullable solo para el histórico.
  - Un validador comprueba que `normalized is None ⇔ not_evaluated`.
  - `Contribution` gana `snapshot: ContributionSnapshot | None` (modelo nuevo: `confidence`, `breakdown`, `multiplier`,
    `subject_kind`, `subject_type`, `normalized_value`, `subject`).
- Nuevo `app/scoring/scale.py` (puro):
  - `canonical_scoring_params(cfg: ScoringConfig) -> JsonValue`: excluye `label`, `description`, `explanation` y `severity`;
    convierte los números a float.
  - `scale_version(params, active, correlation_active, extra_rules, formula_version) -> str`: sha256 de
    `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
- `FORMULA_VERSION = 2` en `app/scoring/exposure.py`.
- Tests de `scale.py`:
  - cambiar un comentario, el orden de las claves o `1` por `1.0` no cambia la versión;
  - cambiar un peso, un collector activo, un tipo, `correlation_active` o `FORMULA_VERSION` sí la cambia;
  - cambiar un `label` o una `explanation`, o la sección `severity`, no la cambia.

### 4. Cálculo puro (ADR-029 (5)–(7))
- `app/scoring/exposure.py`: nuevo `Capabilities` (dataclass congelada: `active: Mapping[str, frozenset[FindingType]]` y
  `correlation_active: bool`).
- Nuevo `app/scoring/attainable.py` (puro, con `Fraction`): `rule_attainable(rule, caps)`,
  `attainable(cfg, caps, scored_rule_ids) -> AttainableResult`. El resultado incluye, por regla, el alcance y su máximo; por
  categoría, el alcanzable y el estado; el total, y `extra_rules`. Convierte con `Fraction(str(x))` y compara por igualdad exacta.
- `ExposureCalculator.compute(..., capabilities: Capabilities, reference_at: datetime)`. El cambio de firma es intencionado y va
  documentado en ADR-029:
  1. Primero calcula las contribuciones (como hoy).
  2. Después calcula el alcance, con la unión de las reglas que han contribuido.
  3. Normaliza.
  4. Rellena `snapshot` en cada contribución.

  Devuelve `ExposureScore | None`: `None` si `attainable_max == 0`.
- Mantener `total` (bruto) y `Score.confidence` sin cambios.
- Tests (`tests/unit/scoring/test_attainable.py` y ampliar `test_exposure.py`, con la copia golden):
  - el máximo es 83 con todos los collectors incorporados activos y la correlación activa;
  - sin `hibp_breaches`: credenciales `not_evaluated` e histórico `partial` (5/10);
  - investigación de solo dominio ≈ 32 (fijar el valor exacto con la configuración real);
  - el filtro `collectors:` de `identity.organization`: `rdap_ip` activo y `rdap_domain` no ⇒ la regla no es alcanzable;
  - unión: un finding que puntúa en una regla sin collector activo la hace alcanzable y la apunta en `extra_rules`;
  - `normalized_total ≤ 100` (propiedad con muchos casos aleatorios deterministas);
  - categoría no evaluada ⇒ `normalized is None`, nunca 0;
  - exactitud: con reglas `0.1 × 3` y `max_points 0.3` sale `complete` (con floats saldría `partial`);
  - nada alcanzable ⇒ `None`;
  - correlación inactiva ⇒ correlación `not_evaluated`;
  - mismo input en distinto orden ⇒ mismo `scale_version` y mismos valores.

### 5. Servicios y fecha de referencia (ADR-029 (4), (8))
- `ConfidenceRunner.run(investigation_id, reference_at: datetime | None = None)` y lo mismo en `ExposureRunner`. Si llega
  `None`, se usa el reloj del servicio (compatibilidad con los tests y la API actuales).
- `Orchestrator._score` y `AnalysisPipeline.run` toman **un** `reference_at = clock()` y se lo pasan a los dos servicios.
- `ExposureService`:
  - recibe `discoverable: Mapping[str, frozenset[FindingType]]` (del registro, inyectado en `app/api/deps.py` y en
    `app/workers/settings.py`);
  - deduce los collectors activos con `collector_runs.list_by_investigation` (estado `SUCCESS`) o, mejor, con un método nuevo
    `CollectorRunRepository.successful_collectors(investigation_id) -> set[str]`;
  - deduce si la correlación está activa con `audit.latest_by_action(inv, CORRELATION_RUN_ACTION) is not None`;
  - registra un aviso por cada collector activo que no esté registrado;
  - si el cálculo devuelve `None`: log `exposure_not_attainable`, sin `Score` ni evento de auditoría de score.
- El evento de auditoría `exposure.run` añade `normalized_total`, `coverage` y `scale_version`.
- Tests (`tests/unit/services/test_scoring_pipeline.py`, `test_orchestrator.py`, `test_real_collectors_pipeline.py`):
  - confianza y exposición reciben el mismo `reference_at` y queda guardado;
  - un collector con un run `SUCCESS` antiguo y un `ERROR` reciente sigue activo;
  - `SKIPPED` no activa;
  - sin correlación terminada, la correlación queda `not_evaluated`;
  - solo `seed_pivot` con éxito ⇒ sin Score;
  - un collector borrado del registro solo genera un aviso.

### 6. Persistencia (ADR-029 (9), (11))
- `app/models/score.py`:
  - `ScoreRow` gana `normalized_total`, `attainable_max`, `coverage`, `scale_version` (String(64)) y `reference_at`
    (UTCDateTime), todas nullable, con los checks de rango;
  - `ScoreContributionRow` gana `snapshot` (JSONType, nullable).
- Migración `0008_exposure_normalization.py` (autogenerate y revisión a mano). Sin relleno: los históricos quedan a NULL.
  Downgrade simétrico.
- `app/repositories/mappers.py` / `scores.py`: escribir y leer los campos nuevos y el `breakdown` ampliado (por categoría:
  `attainable_max`, `coverage`, `coverage_status`, `normalized`; por regla: `attainable` y `rule_max`; `active_collectors`,
  `correlation_active`, `extra_attainable_rules`, `formula_version`). Un `breakdown` antiguo sin esas claves se lee como histórico
  (`None`). La propiedad `CategoryScore.coverage_status` necesita un valor: el mapper usa un objeto de dominio "legacy". **Decidir
  al implementar:** o bien `coverage_status: CoverageStatus | None` solo en el DTO de histórico, o bien un `ExposureScore` con los
  campos nuevos a `None` y categorías sin estado. Recomendado: hacer opcionales en el dominio solo `coverage_status`,
  `attainable_max` y `coverage` cuando `scale_version is None`, con un validador que lo garantice. Anotar la decisión en ADR-029.
- Tests (`tests/unit/repositories/test_scoring_repositories.py` y `tests/integration/test_postgres_scoring.py`):
  - ida y vuelta completa con instantánea;
  - lectura de un score anterior a `0008`;
  - `alembic upgrade head` / `downgrade 0007` / `upgrade` y `alembic check` sin deriva en PostgreSQL 17.

### 7. API y DTOs (ADR-029 (12))
- `app/schemas/score.py`:
  - `ExposureScoreRead` gana `normalized_total`, `attainable_max`, `coverage`, `scale_version`, `reference_at` y
    `is_legacy_scale: bool` (= `scale_version is None`);
  - `CategoryScoreRead` gana `attainable_max`, `coverage`, `coverage_status` y `normalized`;
  - `ContributionRead` gana `confidence` (de la instantánea; `None` en el histórico);
  - `ScoreHistoryItem` gana `normalized_total`, `coverage` y `scale_version`.
- Descripciones del OpenAPI: qué es la puntuación bruta y qué es la normalizada, que "no evaluada" no es 0, y que solo son
  comparables dos scores con la misma `scale_version`.
- Tests (`tests/unit/api/test_scores_reports_audit.py`):
  - campos presentes;
  - una categoría `not_evaluated` da `normalized: null`;
  - un score histórico da `is_legacy_scale: true`;
  - sin Score ⇒ el mismo 404 que hoy.

### 8. Cierre del lote 1
`scripts/check.sh` completo, integración con `OSINT_TEST_*` (PostgreSQL real) y arranque (`uvicorn` + `/api/v1/health`).
Anotar en ADR-029 un apartado de **desviaciones** (⚠ cuando contradigan el ADR) y commit del lote 1.

### 9. Frontend (lote 2)
- `npm run gen:api` (backend en :8000) ⇒ `src/types/openapi.d.ts`.
- `ScoreGauge` / `SummaryTab`:
  - muestran `normalized_total` sobre 100 y, al lado, «cobertura NN %»;
  - si `is_legacy_scale`, muestran `total` con la etiqueta «escala anterior, sin cobertura»;
  - un tooltip explica la cobertura.
- Si la 9a no tiene desglose por categoría, no se añade aquí (es de la 9b). Lo que sí se hace es actualizar
  `docs/phases/phase-09b.md`: `ExposureBreakdown` muestra `normalized`, el alcanzable y un badge de `coverage_status`, con
  «Not evaluated» en lugar de 0.
- Textos en `src/i18n/en.ts`.
- Tests con Vitest + MSW: score normal, con categoría no evaluada e histórico. Ejecutar `npm test` desde un cwd `C:\…` (ADR-028 (6)).

### 10. Documentación (lote 2)
- `docs/phases/phase-11.md` (informes): la sección «Exposure Score» incluye la cobertura, la versión de la escala, las
  categorías «no evaluada» y la fecha de referencia; `exposure.csv` gana esas columnas.
- `docs/phases/phase-12.md`: el modo demo espera la puntuación normalizada con su cobertura.
- `CLAUDE.md`, sección «Estado»: `Revisión 2 (exposure normalizado): completada (ver ADR-029)`, y la siguiente sigue siendo la 9b.
- Repasar que ADR-029 (13) refleje los valores reales medidos en los tests.

### 11. Cierre del lote 2
`scripts/check.sh` completo (incluidos lint, typecheck, Vitest y build) y verificación manual con la pila real o con Docker. En
una investigación de `example.com` se debe ver la puntuación normalizada, la cobertura y la versión de la escala, y el histórico
anterior debe aparecer como escala anterior. Commit del lote 2.

## Criterios de aceptación verificables
```bash
cd backend && uv run pytest -q && uv run ruff check . && uv run black --check . && uv run mypy
uv run pytest -m integration -q                  # con OSINT_TEST_* (PostgreSQL 17)
uv run alembic upgrade head && uv run alembic check
cd ../frontend && npm run lint && npm test -- --run && npm run build
```
- Con todos los collectors incorporados activos, el máximo alcanzable es 83 y la cobertura 0,83.
- `normalized_total ≤ 100` en todos los tests; ninguna categoría `not_evaluated` tiene `normalized` distinto de `None`.
- Tres ejecuciones sobre el mismo input ⇒ mismo `normalized_total` y mismo `scale_version` (extiende `test_n_runs_give_the_same_exposure`).
- Cambiar un comentario de `scoring.yaml` no cambia `scale_version` (sí `scoring_hash`).
- Los golden con la copia congelada siguen pasando sin modificar sus valores esperados.

## Fuera de alcance
- Bajar `min_confidence` a 0 (decisión pendiente; ADR-029 (2)).
- Collectors que descubran emails, teléfonos o nombres reales (seguirán siendo reglas reservadas).
- Recalcular los scores históricos o añadir un endpoint de "recalcular con la escala actual".
- El desglose por categorías en la UI (Fase 9b) y los informes (Fase 11): aquí solo se actualizan sus documentos de fase.
- Los hallazgos pendientes de ADR-028 (findings duplicados por pivots, `sort` en `GET /findings`).

## Riesgos y trampas conocidas
- **Comparaciones engañosas en el histórico:** una misma investigación puede cambiar de `scale_version` entre ejecuciones (por
  ejemplo, si HIBP vuelve a tener clave). La UI no debe dibujar tendencias que mezclen versiones (lo hará la 9b).
- **Unión de reglas:** con los incorporados nunca debería activarse, porque `validate_output` lo impide. Si un test la ve
  activarse con datos reales, es un síntoma de que falta un collector en el registro.
- `Fraction(str(x))` depende de que los valores lleguen como float de Pydantic. Si `ScoringConfig` pasa a `Decimal`, revisarlo.
- La migración añade columnas nullable a tablas que pueden ser grandes: es barata en PostgreSQL 17 (sin reescritura).
- `ExposureCalculator.compute` cambia de firma y tipo de retorno: los tests y el código que lo llaman directamente deben
  actualizarse a la vez.
