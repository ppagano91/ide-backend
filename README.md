# IDE Backend

Backend de la nueva Infraestructura de Datos Espaciales. La Fase 0 dejó la aplicación FastAPI ejecutable. La Fase 1 agregó el esquema interno del catálogo. La Fase 2.1 valida access tokens de Keycloak y separa ese resultado de los permisos de la API. La Fase 2.2 administra las conexiones PostgreSQL/PostGIS registradas en ese catálogo. No incluye pantallas de login, sesiones BFF ni clientes de GeoServer o GeoNetwork.

El informe de inicialización está en [`docs/00_FASE_0_INICIALIZACION.md`](../docs/00_FASE_0_INICIALIZACION.md). El del modelo de datos está en [`docs/01_FASE_1_MODELO_DATOS.md`](../docs/01_FASE_1_MODELO_DATOS.md). El de autenticación está en [`docs/02_FASE_2_1_SEGURIDAD.md`](../docs/02_FASE_2_1_SEGURIDAD.md). El de conexiones externas está en [`docs/02_FASE_2_2_DATA_SOURCES.md`](../docs/02_FASE_2_2_DATA_SOURCES.md). Las decisiones de dominio siguen en [`docs/IDE_ARCHITECTURE_DECISIONS.md`](../docs/IDE_ARCHITECTURE_DECISIONS.md) y [`docs/IDE_DATABASE_DESIGN.md`](../docs/IDE_DATABASE_DESIGN.md).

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

`/health` solo indica que el proceso está vivo. No comprueba PostgreSQL, GeoServer, GeoNetwork ni Keycloak.

`/api/v1/auth/me` exige un access token de Keycloak. No hay endpoint de usuario y contraseña. Si el proveedor no está configurado, esa ruta responde 401 y `/health` sigue disponible. La configuración y el flujo para obtener un token están en el informe de la Fase 2.1.

`/api/v1/data-sources` exige el mismo token y el permiso `data_sources:manage`. Registra metadatos de una conexión. No acepta la contraseña, no abre la base externa al registrarla y no modifica sus tablas. La lista de destinos permitidos la define el despliegue en `IDE_DATA_SOURCE_ALLOWED_TARGETS`. El detalle está en el informe de la Fase 2.2.

## Pruebas y lint

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

`uv run pytest` no abre PostgreSQL, Keycloak ni una base PostGIS externa. Cubre el arranque, `/health`, OpenAPI, los errores, el catálogo, la validación de access tokens generados en la propia prueba y la administración de conexiones con un verificador sustituible. Quedan omitidas las once pruebas que usan la base interna.

Para ejecutarlas hace falta la base interna local ya migrada, llamada `ide`, sin tablas ajenas al catálogo. Leen `IDE_DATABASE_URL` desde `.env`, revierten cada cambio y no se conectan si el destino no cumple esas condiciones. Esas pruebas tampoco abren las direcciones de la lista de destinos:

```powershell
$env:IDE_CATALOG_TEST_USE_APP_DATABASE = "1"
uv run pytest tests/test_catalog_postgres.py tests/test_data_sources_postgres.py
Remove-Item Env:IDE_CATALOG_TEST_USE_APP_DATABASE
```

## Migraciones

Alembic administra solo la base **interna** de la IDE. La revisión `0001_internal_catalog` crea las ocho tablas del catálogo. No usa `Base.metadata.create_all()`.

No ejecutar Alembic contra bases PostgreSQL/PostGIS externas de datos geográficos. Esas bases se registran como fuentes y este proyecto no las migra ni modifica sus tablas.

`IDE_DATABASE_URL` debe apuntar a la base interna antes de estos comandos:

```powershell
uv run alembic upgrade head
uv run alembic downgrade base
uv run alembic current
uv run alembic check
uv run alembic upgrade head --sql
uv run alembic downgrade 0001_internal_catalog:base --sql
```

`upgrade head --sql` y `downgrade 0001_internal_catalog:base --sql` imprimen el SQL sin conectarse. El downgrade offline necesita el rango `revisión:destino`; `downgrade base --sql` no es válido en Alembic.

## Alcance y precaución

La API no emite tokens ni guarda usuarios. Un access token válido no concede administración: el permiso `data_sources:manage` solo aparece si el rol del token está nombrado en `IDE_AUTH_PERMISSION_ROLES`. No hay clave de API estática ni un modo que desactive la validación.

Las conexiones externas solo pueden usar direcciones IP incluidas en `IDE_DATA_SOURCE_ALLOWED_TARGETS`. Si esa variable no está definida, no se puede registrar ninguna. La contraseña no es un campo de la API ni una columna: `credential_reference` apunta a un secreto del despliegue, y el único proveedor incluido lee variables `env:NOMBRE`.

Los códigos de error son estables y están en inglés para que una interfaz futura pueda traducirlos al español o al inglés. Los de plataforma son `internal_error`, `validation_error`, `http_error`, `unauthenticated`, `forbidden` y `authentication_unavailable`. Los de conexiones son `not_found`, `name_conflict`, `source_in_use`, `credential_unavailable`, `destination_not_allowed`, `internal_catalog_forbidden` y `connectivity_failed`. Los mensajes acompañantes son un respaldo técnico, no texto definitivo de la interfaz.
