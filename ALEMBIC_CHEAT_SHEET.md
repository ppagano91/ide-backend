# Alembic — Cheat sheet (PostgreSQL + SQLAlchemy + uv)

## ¿Qué es?

**Alembic** es una herramienta de **migraciones de esquema** para bases de datos usadas con SQLAlchemy. Permite crear revisiones versionadas, aplicar cambios de estructura y (cuando están definidos) revertirlos. **No administra dependencias ni entornos virtuales**: eso lo hace uv.

**Analogía:** `uv.lock` controla versiones de paquetes Python; `alembic_version` registra la revisión de la estructura de la base PostgreSQL. Git guarda el historial de archivos; Alembic aplica cambios de base de datos.

## Elementos de Alembic

```text
ide-backend/
├── alembic.ini                 # Configuración general
├── migrations/
│   ├── env.py                  # Conexión y metadata de modelos
│   ├── script.py.mako          # Plantilla para nuevas revisiones
│   └── versions/               # Historial de migraciones Python
└── src/ide/...                 # Modelos SQLAlchemy
```

- `revision`: identificador de una migración.
- `down_revision`: migración anterior.
- `upgrade()`: cambios al avanzar.
- `downgrade()`: pasos de reversión, si están implementados.
- `head`: última revisión de una línea de migraciones (puede haber múltiples heads si existen ramas).
- `alembic_version`: tabla dentro de la base que registra su revisión aplicada.

## Comandos más utilizados (desde ide-backend/)

| Comando | Significado |
|---|---|
| `uv run alembic current` | Revisiones aplicadas en la base conectada |
| `uv run alembic history` | Historial de migraciones del repositorio |
| `uv run alembic history --verbose` | Historial detallado |
| `uv run alembic heads` | Revisiones finales disponibles en código |
| `uv run alembic revision -m "add dataset"` | Crear revisión vacía para editar manualmente |
| `uv run alembic revision --autogenerate -m "add dataset"` | Generar borrador comparando modelos y base |
| `uv run alembic upgrade head` | Aplicar migraciones pendientes hasta la última revisión |
| `uv run alembic upgrade +1` | Avanzar una revisión |
| `uv run alembic downgrade -1` | Retroceder una revisión (¡puede perder datos!) |
| `uv run alembic check` | Detectar diferencias que generarían migraciones, sin crear archivo |
| `uv run alembic show head` | Mostrar información de la última revisión |

> `--autogenerate` **no aplica** migraciones: crea un archivo candidato que hay que revisar. Requiere configuración correcta de `target_metadata` y conectividad a la base.

## Flujo habitual: agregar una columna

**1.** Editar el modelo SQLAlchemy, por ejemplo agregando `description` a `Dataset`.

**2.** Crear revisión candidata:

```bash
uv run alembic revision --autogenerate -m "add dataset description"
```

**3.** Abrir el nuevo archivo en `migrations/versions/` y revisar cuidadosamente `upgrade()` y `downgrade()`; comprobar nombres, tipos, restricciones, defaults e impactos sobre datos existentes.

**4.** Confirmar conexión a una base de desarrollo de la IDE (variable `IDE_DATABASE_URL`). Luego aplicar:

```bash
uv run alembic upgrade head
uv run alembic current
uv run alembic check
```

**5.** Ejecutar las pruebas de integridad con PostgreSQL.

## ¿Qué hace realmente cada comando?

- **`revision`**: genera un archivo de migración. No modifica la base por sí solo.
- **`revision --autogenerate`**: compara el esquema de la base con `Base.metadata` y propone operaciones. Puede no reconocer todos los cambios.
- **`upgrade head`**: modifica el esquema de la base siguiendo las migraciones faltantes.
- **`downgrade -1`**: ejecuta la reversión de la última revisión si está definida. Puede eliminar columnas y datos.
- **`current`**: lee el estado de la base conectada.
- **`heads`**: lee el estado del código de migraciones.
- **`check`**: revisa si el modelo y la base presentan diferencias detectables por autogeneración.

## Comandos avanzados y precauciones

```bash
uv run alembic upgrade head --sql      # Emitir SQL sin ejecutarlo (requiere soporte/configuración offline)
uv run alembic branches                # Ver puntos de ramificación
uv run alembic show <revision_id>      # Inspeccionar una revisión
uv run alembic downgrade <revision_id> # Revertir hasta una revisión específica
```

**`stamp`** marca una revisión en la tabla de control **sin ejecutar las migraciones**. No es una alternativa normal a `upgrade`; utilizarlo solo al alinear deliberadamente una base existente y después de verificar su esquema.

**Nunca** ejecutar `upgrade`, `downgrade` ni `stamp` sin confirmar primero qué base está configurada. En esta IDE, Alembic **solo administra el PostgreSQL interno del catálogo**. No debe alterar las bases externas registradas en `data_source`.

No regenerar una migración inicial ya aplicada en entornos compartidos para cambiarla silenciosamente: crear una nueva revisión. Revisar cambios destructivos y respaldar datos antes de aplicarlos.

## Diagnóstico rápido

- **`Target database is not up to date`**: existen revisiones pendientes; revisar `current`, `heads` y migraciones antes de generar otra.
- **`Can't locate revision`**: falta un archivo o hay historial incompatible.
- **`Multiple head revisions`**: hay ramas de migración; inspeccionar `heads`/`branches` y resolver conscientemente.
- **La migración autogenerada aparece vacía**: comprobar imports de modelos, `target_metadata` y conexión a la base correcta.
- **`connection refused`**: verificar PostgreSQL y `IDE_DATABASE_URL`.

## Rutina segura en la IDE

```bash
cd ide-backend
uv run alembic current
uv run alembic heads
# Editar modelos SQLAlchemy
uv run alembic revision --autogenerate -m "describe change"
# REVISAR el archivo generado antes de continuar
uv run alembic upgrade head
uv run alembic check
uv run pytest
```

**Documentación oficial:** https://alembic.sqlalchemy.org/en/latest/tutorial.html
