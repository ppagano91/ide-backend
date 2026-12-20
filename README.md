# IDE Backend

Backend de la nueva Infraestructura de Datos Espaciales. La Fase 0 dejó la aplicación FastAPI ejecutable. La Fase 1 agregó el esquema interno del catálogo. La Fase 2.1 valida access tokens de Keycloak y separa ese resultado de los permisos de la API. La Fase 2.2 administra las conexiones PostgreSQL/PostGIS registradas en ese catálogo. La Fase 2.3 descubre esquemas, tablas y vistas de una fuente activa y permite registrarlas en `data_resource`. Las tablas administrativas viven en el esquema `ide_catalog`. La Fase 2.6 inicia la sesión del navegador en Keycloak: el navegador recibe una cookie HttpOnly y los tokens quedan en el servidor. La Fase 3.1 agrega el frontend React en [`ide-frontend`](../ide-frontend/README.md) y el origen CORS que ese navegador necesita. La Fase 3.2 deja la raíz de ese frontend como acceso público y administra las conexiones desde `/admin`. La Fase 3.3 administra desde ese frontend los esquemas autorizados y descubre tablas y vistas sin registrarlas. La Fase 3.4 registra desde ese frontend un recurso descubierto y configura sus columnas y el SRID de visualización. La Fase 3.4.1 muestra en el navegador un nombre de presentación tomado del access token ya verificado. La Fase 5.1 administra instancias GeoServer desde FastAPI. La Fase 5.2 publica un dataset PostGIS público como capa WMS/WFS. El detalle está en [`docs/17_FASE_5_1_INSTANCIAS_GEOSERVER.md`](../docs/17_FASE_5_1_INSTANCIAS_GEOSERVER.md) y [`docs/18_FASE_5_2_PUBLICACION_DATASETS_GEOSERVER.md`](../docs/18_FASE_5_2_PUBLICACION_DATASETS_GEOSERVER.md).

El informe de inicialización está en [`docs/00_FASE_0_INICIALIZACION.md`](../docs/00_FASE_0_INICIALIZACION.md). El del modelo de datos está en [`docs/01_FASE_1_MODELO_DATOS.md`](../docs/01_FASE_1_MODELO_DATOS.md). El de autenticación está en [`docs/02_FASE_2_1_SEGURIDAD.md`](../docs/02_FASE_2_1_SEGURIDAD.md). El de conexiones externas está en [`docs/02_FASE_2_2_DATA_SOURCES.md`](../docs/02_FASE_2_2_DATA_SOURCES.md). El traslado del catálogo a `ide_catalog` está en [`docs/02_ADECUACION_ESQUEMA_INTERNO.md`](../docs/02_ADECUACION_ESQUEMA_INTERNO.md). El descubrimiento y registro de recursos está en [`docs/02_FASE_2_3_DATA_RESOURCES.md`](../docs/02_FASE_2_3_DATA_RESOURCES.md). El uso de la misma base física con un rol restringido está en [`docs/02_ADECUACION_CONEXIONES_MISMA_DB.md`](../docs/02_ADECUACION_CONEXIONES_MISMA_DB.md). Las credenciales por fuente y los esquemas autorizados están en [`docs/02_ADECUACION_CREDENCIALES_ESQUEMAS.md`](../docs/02_ADECUACION_CREDENCIALES_ESQUEMAS.md). La unificación del almacén cifrado está en [`docs/03_UNIFICACION_ALMACENAMIENTO_CREDENCIALES.md`](../docs/03_UNIFICACION_ALMACENAMIENTO_CREDENCIALES.md). La sesión de navegador está en [`docs/07_FASE_2_6_AUTENTICACION_BFF.md`](../docs/07_FASE_2_6_AUTENTICACION_BFF.md). El frontend inicial y el ajuste CORS están en [`docs/08_FASE_3_1_FRONTEND_INICIAL_AUTH.md`](../docs/08_FASE_3_1_FRONTEND_INICIAL_AUTH.md). La administración de conexiones desde el navegador está en [`docs/09_FASE_3_2_ADMINISTRACION_CONEXIONES.md`](../docs/09_FASE_3_2_ADMINISTRACION_CONEXIONES.md). Los esquemas autorizados y el descubrimiento desde el navegador están en [`docs/10_FASE_3_3_ESQUEMAS_DESCUBRIMIENTO.md`](../docs/10_FASE_3_3_ESQUEMAS_DESCUBRIMIENTO.md). El registro y la configuración de columnas desde el navegador están en [`docs/11_FASE_3_4_REGISTRO_RECURSOS_COLUMNAS.md`](../docs/11_FASE_3_4_REGISTRO_RECURSOS_COLUMNAS.md). La consolidación visual y el nombre de presentación están en [`docs/12_FASE_3_4_1_CONSOLIDACION_UI_UX.md`](../docs/12_FASE_3_4_1_CONSOLIDACION_UI_UX.md). Las decisiones de dominio siguen en [`docs/IDE_ARCHITECTURE_DECISIONS.md`](../docs/IDE_ARCHITECTURE_DECISIONS.md) y [`docs/IDE_DATABASE_DESIGN.md`](../docs/IDE_DATABASE_DESIGN.md).

## Requisitos

- Python 3.12.
- [uv](https://docs.astral.sh/uv/) 0.13 o posterior, compatible con el `uv.lock` del repositorio.
- PostgreSQL para aplicar migraciones y para las pruebas de integridad del catálogo. No hace falta un servidor en ejecución para instalar el proyecto, arrancar `/health`, validar tokens de prueba ni correr `uv run pytest`. PostGIS sigue perteneciendo a las fuentes externas. Keycloak tampoco hace falta para las pruebas: usan claves generadas en el proceso.

## Instalación

Desde este directorio:

```powershell
uv python install 3.12
uv sync --frozen
```

`uv sync --frozen` instala el proyecto y las herramientas de desarrollo con las versiones exactas de `uv.lock`. No utiliza rangos abiertos de librerías.

Copiar la configuración de ejemplo y completar los marcadores en un archivo local que no se versiona:

```powershell
Copy-Item .env.example .env
```

`IDE_ENVIRONMENT` e `IDE_DATABASE_URL` son obligatorias. GeoServer y GeoNetwork no lo son: si sus variables no están definidas, la aplicación igual arranca. La URL de base debe usar el esquema `postgresql+psycopg://`. No hace falta que ese servidor responda para `GET /health`.

## Ejecución

Con las variables ya definidas en `.env`:

```powershell
uv run uvicorn ide.main:app --host 127.0.0.1 --port 8000
```

- Salud del proceso: `http://127.0.0.1:8000/health`
- Swagger: `http://127.0.0.1:8000/docs`
- OpenAPI: `http://127.0.0.1:8000/openapi.json`
- Identidad autenticada: `http://127.0.0.1:8000/api/v1/auth/me`
- Conexiones externas: `http://127.0.0.1:8000/api/v1/data-sources`
- Recursos registrados: `http://127.0.0.1:8000/api/v1/data-resources`

`/health` solo indica que el proceso está vivo. No comprueba PostgreSQL, GeoServer, GeoNetwork ni Keycloak.

`/api/v1/auth/me` acepta un access token de Keycloak o la cookie de sesión. No hay endpoint de usuario y contraseña. Si el proveedor no está configurado, esa ruta responde 401 y `/health` sigue disponible. El navegador entra por `GET /api/v1/auth/login`, vuelve a `GET /api/v1/auth/callback` y consulta `GET /api/v1/auth/session`. `POST /api/v1/auth/logout` cierra la sesión del servidor. El detalle está en los informes de la Fase 2.1 y de la Fase 2.6.

Un navegador en otro origen solo puede usar la cookie si `IDE_CORS_ALLOWED_ORIGINS` nombra ese origen. En local es `http://127.0.0.1:5173`. La lista no admite `*`. Sin esa variable, la API no envía encabezados CORS y Postman sigue entrando con Bearer. El frontend se levanta desde `ide-frontend`.

`/api/v1/data-sources` exige el mismo token y el permiso `data_sources:manage`. El alta recibe la credencial como dato de entrada, la guarda cifrada y devuelve solo la referencia `local:`. No abre la base externa al registrarla salvo cuando el destino es la propia base del catálogo, y no modifica sus tablas. La lista de destinos permitidos la define el despliegue en `IDE_DATA_SOURCE_ALLOWED_TARGETS`. El detalle está en el informe de unificación de credenciales.

El descubrimiento usa una fuente activa: `GET /api/v1/data-sources/{id}/schemas`, `GET /api/v1/data-sources/{id}/resources` y `GET /api/v1/data-sources/{id}/resources/{schema}/{name}` exigen `data_resources:discover`. Registrar y verificar (`/api/v1/data-resources`) exige `data_resources:manage`. Los esquemas descubribles son los habilitados para esa fuente en `data_source_schema`. Una fuente nueva no tiene ninguno. `ide_catalog` y los esquemas de sistema siguen excluidos. El detalle está en el informe de la Fase 2.3 y en la adecuación de credenciales.

`GET /api/v1/data-resources/{id}/columns` exige `data_resources:discover` y combina la estructura vigente de PostgreSQL con las preferencias de `data_resource_column`. `PUT .../columns/{column}/config` reemplaza la preferencia completa. `PATCH` en la misma ruta cambia solo las propiedades enviadas. `PATCH .../display-srid` guarda el SRID de visualización. Las tres exigen `data_resources:manage` y no alteran la tabla externa. El detalle está en el informe de la Fase 2.4.

`PATCH /api/v1/data-resources/{id}/status` exige `data_resources:manage` y activa el recurso solo después de la verificación existente. `GET /api/v1/data-resources/{id}/records` exige `data_resources:discover` y lee una página del objeto ya registrado. El cliente no elige esquema ni tabla. El detalle está en el informe de la Fase 2.5.

`/api/v1/datasets` exige `datasets:manage`. Crea, lista y actualiza datasets del catálogo interno. Cada dataset identifica un solo recurso registrado. El alta queda `INACTIVE` y `PRIVATE`. No abre la base externa, no crea publicaciones y no expone el dataset al público. El detalle está en el informe de la Fase 4.

`/api/v1/publications` exige `publications:manage`. Publica un dataset activo y público en una instancia GeoServer activa, sobre un workspace existente. GeoServer recibe una conexión PostGIS propia. La contraseña del datastore se guarda cifrada y no vuelve en la respuesta. El detalle está en el informe de la Fase 5.2.

## Pruebas y lint

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

`uv run pytest` no abre PostgreSQL, Keycloak ni una base PostGIS externa. Cubre el arranque, `/health`, OpenAPI, los errores, el catálogo, la validación de access tokens generados en la propia prueba, la sesión de navegador con un proveedor simulado, el origen CORS del navegador, la administración de conexiones, el almacén local de secretos, el descubrimiento de recursos, la configuración de columnas y la consulta de registros con lectores sustituibles. La última corrida fue `195 passed, 15 skipped`. Quedan omitidas las quince pruebas que usan PostgreSQL.

Para las de integridad hace falta la base interna local ya migrada a `0004_auth_sessions`, llamada `ide`, con las tablas del catálogo en `ide_catalog` y sin tablas ajenas en ese esquema. Leen `IDE_DATABASE_URL` desde `.env`, revierten cada cambio y no se conectan si el destino no cumple esas condiciones. Esta fase no ejecutó `alembic upgrade` sobre `ide`. Esas pruebas tampoco abren las direcciones de la lista de destinos:

```powershell
$env:IDE_CATALOG_TEST_USE_APP_DATABASE = "1"
uv run pytest tests/test_catalog_postgres.py tests/test_data_sources_postgres.py
Remove-Item Env:IDE_CATALOG_TEST_USE_APP_DATABASE
```

La prueba de descubrimiento crea y elimina la base desechable `ide_discovery_test` y el rol `ide_geo_reader`. También activa el recurso de prueba y lee una página con filtros y geometrías. Necesita PostGIS disponible en el servidor local. No toca la base `ide`:

```powershell
$env:IDE_RESOURCE_DISCOVERY_TEST = "1"
uv run pytest tests/test_data_resources_postgres.py
Remove-Item Env:IDE_RESOURCE_DISCOVERY_TEST
```

La prueba de la misma base física crea y elimina `ide_same_source_test` e `ide_other_source_test`, junto con roles de prueba. No toca la base `ide` ni ejecuta `scripts/local_ide_reader.sql`:

```powershell
$env:IDE_SAME_DATABASE_SOURCE_TEST = "1"
uv run pytest tests/test_same_database_source.py
Remove-Item Env:IDE_SAME_DATABASE_SOURCE_TEST
```

La prueba de sesiones crea y elimina la base desechable `ide_auth_bff_test`. Comprueba que la fila cifrada sobrevive a un engine nuevo y que dos renovaciones concurrentes usan un solo refresh. No toca la base `ide`:

```powershell
$env:IDE_AUTH_SESSION_TEST = "1"
uv run pytest tests/test_auth_bff.py::test_postgres_session_survives_a_new_engine_and_refreshes_once
Remove-Item Env:IDE_AUTH_SESSION_TEST
```

La prueba de traslado crea y elimina la base desechable `ide_schema_migration`. No toca la base `ide`:

```powershell
$env:IDE_CATALOG_MIGRATION_TEST = "1"
uv run pytest tests/test_catalog_move.py
Remove-Item Env:IDE_CATALOG_MIGRATION_TEST
```

## Migraciones

Alembic administra solo la base **interna** de la IDE. `0001_internal_catalog` crea las ocho tablas en `public`. `0002_catalog_schema` las mueve a `ide_catalog` junto con sus índices, claves e identidades. `0003_source_schemas` agrega `data_source_schema` en `ide_catalog`. `0004_auth_sessions` agrega `auth_transaction` y `auth_session` en el mismo esquema. `0005_access_control` agrega usuarios, perfiles y permisos. `alembic_version` también queda en `ide_catalog`. No se usa `Base.metadata.create_all()`.

No ejecutar Alembic contra bases PostgreSQL/PostGIS externas de datos geográficos. Esas bases se registran como fuentes y este proyecto no las migra ni modifica sus tablas. El autogenerado ignora todo esquema que no sea `ide_catalog`.

`IDE_DATABASE_URL` debe apuntar a la base interna antes de estos comandos:

```powershell
uv run alembic upgrade head
uv run alembic current
uv run alembic check
uv run alembic upgrade head --sql
uv run alembic downgrade 0002_catalog_schema:0001_internal_catalog --sql
uv run alembic downgrade 0001_internal_catalog:base --sql
```

`upgrade head` es el camino para aplicar el cambio. `current` debe mostrar `0006_geoserver_instances (head)` y `check` no debe proponer operaciones. Los comandos `--sql` imprimen SQL sin conectarse. El downgrade offline necesita el rango `revisión:destino`. Volver a `0001_internal_catalog` regresa las ocho tablas originales a `public`, elimina `data_source_schema` y elimina las tablas de sesión. `downgrade base` elimina el catálogo y no debe usarse sobre una base con datos que haya que conservar.

## Alcance y precaución

La API no entrega al navegador los tokens de Keycloak. Emite una cookie de sesión opaca. Keycloak autentica. Los permisos funcionales salen del catálogo: un access token válido no concede administración por sí solo. `data_sources:manage` administra conexiones. `data_resources:discover` consulta esquemas, relaciones y columnas de un recurso registrado. `data_resources:manage` registra y verifica recursos, y guarda preferencias de columnas y el SRID de visualización. `datasets:manage` administra datasets. `users:manage` y `profiles:manage` administran usuarios y perfiles. `geoserver:manage` administra instancias GeoServer. Un usuario nuevo queda sin perfiles. El primer administrador se crea con `uv run python -m ide.modules.access.bootstrap --issuer URL --subject SUB`. El detalle está en [`docs/16_FASE_4_1_USUARIOS_PERFILES_PERMISOS.md`](../docs/16_FASE_4_1_USUARIOS_PERFILES_PERMISOS.md). No hay clave de API estática ni un modo que desactive la validación.

Las conexiones externas solo pueden usar direcciones IP incluidas en `IDE_DATA_SOURCE_ALLOWED_TARGETS`. Si esa variable no está definida, no se puede registrar ninguna. Cada credencial de `data_source` se guarda cifrada con AES-GCM en `IDE_SECRET_STORE_DIR`. La clave está en `IDE_SECRET_MASTER_KEY`, fuera de la base y del repositorio. El alta y el reemplazo reciben la credencial y no la devuelven. Sin clave o sin directorio, esas operaciones responden `master_key_unavailable` y el proceso no genera otra clave. `IDE_DATABASE_URL` sigue siendo la conexión administrativa y no usa ese almacén. El almacén de archivos no reemplaza un gestor de secretos empresarial. Los esquemas se habilitan por fuente; `ide_catalog` y los esquemas de sistema no pueden incluirse. Habilitar un nombre no otorga privilegios PostgreSQL.

La conexión de `IDE_DATABASE_URL` administra `ide_catalog` y no se reutiliza para descubrir tablas geográficas. Una fuente puede apuntar a la misma base física si el rol de esa conexión es restringido: sin superusuario, sin `CREATEROLE`, sin `BYPASSRLS`, sin `pg_read_all_data` ni `pg_write_all_data`, y sin acceso ni `SET ROLE` hacia el rol del catálogo. La comprobación se repite al registrar esa base, al verificar, al habilitar y al descubrir. El esquema `ide_catalog` sigue excluido del descubrimiento. El script de ejemplo para un rol local está en `scripts/local_ide_reader.sql`; no se ejecuta solo. El detalle está en el informe de conexiones en la misma base.

Los códigos de error son estables y están en inglés para que una interfaz futura pueda traducirlos al español o al inglés. Los de plataforma son `internal_error`, `validation_error`, `http_error`, `unauthenticated`, `forbidden`, `authentication_unavailable`, `bff_not_configured`, `login_state_invalid`, `login_failed` y `csrf_required`. Los de conexiones son `not_found`, `name_conflict`, `source_in_use`, `credential_unavailable`, `master_key_unavailable`, `master_key_invalid`, `destination_not_allowed`, `catalog_role_forbidden`, `schema_not_allowed`, `schema_not_found` y `connectivity_failed`. Los de recursos agregan `source_not_found`, `object_not_found`, `source_inactive`, `resource_conflict`, `discovery_forbidden`, `column_not_found`, `primary_geometry_conflict`, `geometry_not_spatial`, `column_not_editable`, `display_names_invalid`, `srid_not_found` y `srid_unavailable`. Los mensajes acompañantes son un respaldo técnico, no texto definitivo de la interfaz.
