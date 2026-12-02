# SkipList para PostgreSQL

Extensión de PostgreSQL escrita en C que implementa una **Skip List en memoria** como estructura de indexación alternativa al B-tree. Asocia claves enteras (`int4`) con el `ctid` de cada fila, de modo que se puede localizar una tupla o un rango de tuplas sin recorrer la tabla.

Proyecto desarrollado para el curso de Bases de Datos 2 (BD2). Incluye, además de la extensión, un banco de pruebas que la compara contra B-tree y escaneo secuencial, y un experimento de distribución de datos sobre tres nodos PostgreSQL.

## Contenido

- [¿Cómo funciona?](#cómo-funciona)
- [Inicio rápido](#inicio-rápido)
- [API SQL](#api-sql)
- [Ejemplo completo](#ejemplo-completo)
- [Benchmarks](#benchmarks)
- [Experimento distribuido](#experimento-distribuido)
- [Limitaciones](#limitaciones)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Comandos útiles](#comandos-útiles)

## ¿Cómo funciona?

Una Skip List es una lista enlazada ordenada con "carriles rápidos" de varios niveles. Cada nodo recibe un nivel aleatorio (con probabilidad `p = 0.5` de subir cada nivel, máximo 32), lo que da búsquedas, inserciones y borrados en **O(log n) esperado** sin necesidad de rebalanceo.

```
Nivel 3:  HEAD ───────────────────────► 30 ───────────► NULL
Nivel 2:  HEAD ──────────► 10 ────────► 30 ───────────► NULL
Nivel 1:  HEAD ──► 5 ───► 10 ──► 20 ──► 30 ──► 40 ───► NULL
```

En esta implementación:

- Cada nodo guarda `(clave int32, ctid)`. La búsqueda devuelve el `ctid`, que luego se usa para leer la fila directamente (`WHERE ctid = ...`).
- La lista vive en un `MemoryContext` propio (`skiplist_backend`) colgado de `TopMemoryContext`, y se referencia desde una variable estática: **es una estructura por sesión (backend)**, no compartida ni persistente.
- `sl_build` recorre la tabla con un cursor SPI en lotes de 1000 filas e inserta cada par `(clave, ctid)`.
- Las búsquedas por rango localizan el límite inferior y recorren el nivel 0 hasta superar el límite superior.

El núcleo de la estructura (`skiplist.c` / `skiplist.h`) es independiente de PostgreSQL salvo por la asignación de memoria (`palloc`/`pfree`) y el tipo `ItemPointerData`. La capa de integración está en `skiplist_pg.c`.

## Inicio rápido

### Requisitos

- Docker y Docker Compose
- (Opcional, para los benchmarks) Python 3.11+ y `psycopg`

### Levantar el entorno

```bash
git clone https://github.com/JoacoRFM/SkipList-Postgree-Implementation.git
cd SkipList-Postgree-Implementation

docker compose up -d --build
docker compose ps
```

La imagen parte de `postgres:18` (Debian bookworm), compila la extensión con PGXS e inicia el servidor con estas credenciales:

| Parámetro  | Valor       |
|------------|-------------|
| Host       | `127.0.0.1` |
| Puerto     | `55432`     |
| Base       | `bd2`       |
| Usuario    | `bd2`       |
| Contraseña | `bd2_local` |

Conectarse con `psql`:

```bash
docker compose exec postgres psql -U bd2 -d bd2
```

Activar la extensión (una vez por base de datos):

```sql
CREATE EXTENSION IF NOT EXISTS skiplist;
```

## API SQL

| Función | Retorna | Descripción |
|---|---|---|
| `sl_build(tabla regclass, columna text)` | `bigint` | Descarta la lista actual y la reconstruye leyendo `(columna, ctid)` de toda la tabla. Devuelve el número de claves indexadas. La columna debe ser `integer`. |
| `sl_search(clave integer)` | `tid` | Devuelve el `ctid` asociado a la clave, o `NULL` si no existe. |
| `sl_range(lo integer, hi integer)` | `SETOF tid` | Devuelve los `ctid` de todas las claves en `[lo, hi]`, ordenados por clave. |
| `sl_insert(clave integer, tid tid)` | `boolean` | Inserta un par clave/`ctid`. Si la clave ya existe, **actualiza** su `ctid`. |
| `sl_count()` | `bigint` | Número de claves en la lista de la sesión actual. |
| `sl_clear()` | `void` | Vacía la lista y libera su memoria. |

Las filas se recuperan filtrando por `ctid`:

```sql
-- Búsqueda puntual
SELECT * FROM alumnos WHERE ctid = sl_search(2);

-- Búsqueda por rango
SELECT * FROM alumnos WHERE ctid = ANY (ARRAY(SELECT sl_range(1, 5)));
```

## Ejemplo completo

```sql
CREATE TABLE alumnos (id INTEGER PRIMARY KEY, nombre TEXT, edad INTEGER);
INSERT INTO alumnos VALUES (1, 'Ana', 20), (2, 'Luis', 21), (3, 'Maria', 19);

-- Construir la Skip List sobre la columna id
SELECT sl_build('alumnos'::regclass, 'id');   -- 3
SELECT sl_count();                            -- 3

-- Búsqueda puntual
SELECT * FROM alumnos WHERE ctid = sl_search(2);

-- Rango
SELECT * FROM alumnos WHERE ctid = ANY (ARRAY(SELECT sl_range(1, 3)));

-- Mantener la lista al insertar: capturar el ctid con RETURNING
WITH nuevo AS (
    INSERT INTO alumnos (id, nombre, edad)
    VALUES (4, 'Pedro', 22)
    RETURNING id, ctid
)
SELECT sl_insert(id, ctid) FROM nuevo;

-- Limpiar
SELECT sl_clear();
```

## Benchmarks

`benchmark.py` compara tres métodos sobre una tabla temporal `bench_data(id, payload)`:

- **`seq`**: escaneo secuencial (sin índice)
- **`btree`**: índice B-tree nativo
- **`skiplist`**: esta extensión (`sl_build`, `sl_search`, `sl_range`, `sl_insert`)

### Cargas de trabajo

| Código | Descripción |
|---|---|
| `build` | Construcción del índice |
| `W1` | Búsquedas puntuales exitosas (10 000 operaciones) |
| `W2` | Búsquedas puntuales de claves inexistentes (10 000) |
| `W3` | Inserciones de `n/10` filas nuevas, manteniendo el índice |
| `W4` | Búsquedas por rango de 100 filas (1 000 rangos) |

### Conjuntos de datos

| Familia | Descripción |
|---|---|
| `D1` | Claves secuenciales `1..n` |
| `D2` | Claves aleatorias uniformes |
| `D3` | Distribución sesgada: 80 % de las consultas caen en el primer 20 % de las claves (solo `W1`) |

Las semillas son fijas (`20261130+N` para los datos, `20261201+N` para las operaciones), y el orden de los métodos rota entre repeticiones. Cada resultado se valida con `assert` contra el conteo y la suma esperados.

### Ejecución

```bash
pip install "psycopg[binary]"

# Prueba rápida
python benchmark.py --quick --sizes 100000 --reps 1

# Corrida completa (por defecto: D2 D3 D1, n = 100k / 500k / 1M, 5 repeticiones)
python benchmark.py

# Generar los resúmenes con medianas (.tsv)
python summarize.py results
```

Se puede apuntar a otra instancia con la variable `BD2_DSN`. Los resultados se guardan en `results/index/` (CSV, metadatos JSON y planes `EXPLAIN (ANALYZE, BUFFERS)`).

### Resultados incluidos (D2, claves aleatorias, mediana de 5 repeticiones)

Tiempo total por carga de trabajo, en milisegundos, para **n = 1 000 000**:

| Carga | Seq | B-tree | Skip List |
|---|---:|---:|---:|
| `W1` búsqueda exitosa (10 000 ops) | 379 679 | 271.9 | **87.2** |
| `W2` búsqueda fallida (10 000 ops) | 377 919 | 169.6 | **40.8** |
| `W3` inserciones (100 000 filas) | 253.5 | 411.2 | 324.5 |
| `W4` rangos de 100 filas (1 000 ops) | 43 183 | 261.8 | **233.8** |
| `build` | 0 | **336.6** | 1 124.9 |
| Tamaño del índice | 0 | **21.4 MiB** | 64 MiB |

Con n = 100 000 la diferencia entre B-tree y Skip List casi desaparece en las lecturas (`W1`: 46.0 ms vs 42.2 ms). Con distribución sesgada (D3, n = 1M) la Skip List también gana en `W1`: 62.6 ms vs 227.5 ms del B-tree. Los CSV completos están en [`index/`](index/).

**Cómo leer estos números.** La Skip List en memoria es más rápida en lecturas puntuales a gran escala, pero cuesta unas 3× más en construcción y memoria, y solo existe mientras dure la sesión. No es un reemplazo del B-tree, que es persistente, transaccional y está integrado en el planificador. Además, los resultados provienen de una sola máquina (Windows + Docker), con datos en caché ("warm"), tablas temporales y las comparaciones de la Skip List hechas mediante `sl_search` + filtro por `ctid`; conviene tomarlos como orden de magnitud y no como valores absolutos.

## Experimento distribuido

`distributed.py` simula una base de datos distribuida con **3 nodos PostgreSQL** (A, B, C) y compara dos estrategias de fragmentación de la tabla `orders` (1 000 000 de filas) con `customers` y `products` replicadas en todos los nodos.

| Estrategia | Criterio |
|---|---|
| `region` | Rangos contiguos de `id`: un tercio de la tabla por nodo |
| `hash` | `(id - 1) % 3`: filas repartidas en round-robin |

Latencias simuladas entre nodos: **A–B 20 ms, A–C 40 ms, B–C 25 ms** (RTT inyectado como `sleep` por cada petición remota; el SQL y las transacciones son reales). La mezcla de operaciones es 50 consultas puntuales, 10 regionales, 10 globales y 30 inserciones, en tres escenarios: `normal`, `hotA` (80 % del tráfico origina en A) y `failureC` (el nodo C se detiene con Docker).

```bash
docker compose -p bd2-distributed -f compose.distributed.yaml up -d --build --wait
python distributed.py --reps 5
python summarize.py results
```

Los nodos quedan expuestos en `127.0.0.1:55433` (A), `55434` (B) y `55435` (C).

### Resultados incluidos (escenario `normal`, mediana en ms)

| Operación | `region` | `hash` |
|---|---:|---:|
| Consulta puntual | 0.72 | 21.7 |
| Consulta regional | 86.2 | 216.6 |
| Consulta global | 299.7 | 325.0 |
| Inserción | 4.2 | 25.5 |

Con `failureC`, las consultas globales fallan en ambas estrategias (0 % de disponibilidad, porque contactan a todos los nodos). Las regionales siguen funcionando un 66 % del tiempo con `region`, pero **0 %** con `hash`, ya que ese esquema necesita a todos los nodos. Detalle en [`distributed/`](distributed/), incluido `local_index.csv` con la comparación B-tree vs Skip List dentro de cada nodo.

## Limitaciones

Es una implementación académica; conviene tener presente lo siguiente:

- **No es un método de acceso real.** El planificador de PostgreSQL no la usa de forma automática: hay que invocar las funciones `sl_*` explícitamente.
- **Por sesión y volátil.** Cada conexión tiene su propia lista; se pierde al cerrar la sesión y hay que reconstruirla con `sl_build`.
- **No sigue los cambios de la tabla.** `UPDATE`, `DELETE` y `VACUUM` no se reflejan: un `ctid` puede quedar obsoleto. Tras modificaciones, hay que reconstruir o llamar a `sl_insert` manualmente.
- **Sin control de concurrencia ni WAL ni MVCC.** La lista no participa en transacciones ni en la recuperación ante fallos.
- **Solo columnas `integer` (`int4`).** Las filas con clave `NULL` se omiten.
- **Claves únicas.** Insertar una clave repetida sobrescribe su `ctid` en lugar de añadir una entrada.
- **`skiplist_delete` existe en C pero no está expuesta en SQL.**
- Los niveles se generan con `rand()` de libc.

## Estructura del repositorio

```
.
├── skiplist.h / skiplist.c      Skip List genérica (crear, buscar, insertar, borrar, rango, validar)
├── skiplist_pg.c                Funciones SQL (SPI, cursor, contexto de memoria)
├── skiplist--1.0.sql            Definición de las funciones de la extensión
├── skiplist.control             Metadatos de la extensión
├── Makefile                     Compilación con PGXS
├── Dockerfile                   Imagen de PostgreSQL con la extensión instalada
├── compose.yaml                 Instancia única (puerto 55432)
├── compose.distributed.yaml     Tres nodos para el experimento distribuido
├── benchmark.py                 Benchmark seq / B-tree / Skip List
├── distributed.py               Experimento de fragmentación en 3 nodos
├── summarize.py                 Resúmenes (medianas) de los CSV
├── index/                       Resultados de los benchmarks de indexación
└── distributed/                 Resultados del experimento distribuido
```

## Comandos útiles

### Docker

```bash
docker compose up -d --build          # Iniciar y compilar
docker compose ps                     # Estado de los servicios
docker compose logs postgres          # Logs del servidor
docker compose restart postgres       # Reiniciar
docker compose down                   # Detener (conserva los datos)
docker compose down -v                # Detener y borrar los datos
```

### psql

```
\l            Listar bases de datos
\dt           Listar tablas
\d alumnos    Estructura de una tabla
\dx           Extensiones instaladas
\q            Salir
```
