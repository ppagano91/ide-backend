# IDE Backend

Backend de la nueva Infraestructura de Datos Espaciales. Esta revisión corresponde a la **Fase 0**: aplicación FastAPI ejecutable, configuración, preparación de SQLAlchemy/Alembic y pruebas básicas. No incluye el catálogo, las entidades ni las integraciones de negocio.

El informe de esta fase está en [`docs/00_FASE_0_INICIALIZACION.md`](../docs/00_FASE_0_INICIALIZACION.md). Las decisiones de dominio siguen en [`docs/IDE_ARCHITECTURE_DECISIONS.md`](../docs/IDE_ARCHITECTURE_DECISIONS.md) y [`docs/IDE_DATABASE_DESIGN.md`](../docs/IDE_DATABASE_DESIGN.md).

## Requisitos

- Python 3.12.
- [uv](https://docs.astral.sh/uv/) 0.13 o posterior, compatible con el `uv.lock` del repositorio.
- PostgreSQL/PostGIS solo será necesario cuando existan migraciones y casos de uso. No hace falta un servidor en ejecución para instalar el proyecto, arrancar `/health` ni correr las pruebas.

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

`/health` solo indica que el proceso está vivo. No comprueba PostgreSQL, GeoServer ni GeoNetwork.

La API versionada queda reservada en `/api/v1`. En esta fase no publica operaciones de negocio.

## Pruebas y lint

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Las pruebas usan `TestClient` y no abren una conexión PostgreSQL.

## Migraciones

Alembic está preparado para la base **interna** de la IDE. El directorio `migrations/versions/` no contiene revisiones y no hay tablas declaradas.

No ejecutar Alembic contra bases PostgreSQL/PostGIS externas de datos geográficos. Esas bases se registrarán más adelante como fuentes y no se migran desde este proyecto.

Cuando existan revisiones, el comando de aplicación será:

```powershell
uv run alembic upgrade head
```

Ese comando sí exige que `IDE_DATABASE_URL` apunte a la base interna y que el servidor esté disponible. No forma parte de la verificación de esta fase.

## Alcance y precaución

No hay autenticación ni permisos. Los únicos recursos HTTP son la salud del proceso y la documentación. No exponer este proceso como si ya protegiera el catálogo o los servicios geográficos.

Los códigos de error (`internal_error`, `validation_error`, `http_error`) son estables y están en inglés para que una interfaz futura pueda traducirlos al español o al inglés. Los mensajes acompañantes son un respaldo técnico, no texto definitivo de la interfaz.
