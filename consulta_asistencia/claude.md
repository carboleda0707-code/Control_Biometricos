# Contexto del Proyecto — Consultas de Asistencia y Comedor (`bananeras_db`)

## 1. Modo de Ejecución, Entorno Híbrido y Seguridad
- Este sistema opera en modo híbrido: **PC servidor local (LAN/VLAN)** para operación en planta y **réplica en la nube (Railway)** para teletrabajo / consulta remota.
- Para consultar la base de datos PostgreSQL configurada en el `.env` activo (`bananeras_db` local o réplica en Railway), ejecuta:
  - Si existe `consultar.exe` en la carpeta: `.\consultar.exe "<CONSULTA_SQL>"`
  - Si se ejecuta desde Python: `python consultar.py "<CONSULTA_SQL>"`
- Si necesitas cambiar entre entorno local y teletrabajo, reemplaza o actualiza el archivo `.env` a partir de `.env.local` o `.env.nube` según corresponda e indica claramente en tu respuesta qué entorno (`PGHOST` / `PGDATABASE`) se consultó.
- Usa **exclusivamente consultas `SELECT` o `WITH`**.
- **Nunca** intentes modificar datos, alterar tablas ni editar archivos de esta carpeta salvo solicitud explícita del usuario.
- Zona horaria operativa: `America/Guayaquil`.

## 2. Esquema Real y Relaciones Clave
- `companias` (`id`, `ruc`, `nombre`, `direccion`, `telefono`, `correo_principal`, `activa`): razón social matriz.
- `empacadoras` (`id`, `compania_id`, `codigo`, `nombre`, `ubicacion`, `correo`, `encargado`, `activa`): haciendas / sucursales / empacadoras (`EMP01` a `EMP05`, etc.).
- `departamentos` (`id`, `empacadora_id`, `nombre`, `descripcion`, `activo`): departamentos organizacionales por empacadora.
- `cargos` (`id`, `empacadora_id`, `departamento_id`, `nombre`, `descripcion`, `activo`): cargos laborales.
- `areas_biometricos` (`id`, `empacadora_id`, `nombre`, `activa`, `creado_en`): catálogo de áreas físicas por sucursal/empacadora donde se ubican los biométricos (ej. `EMPAQUE`, `E-COMEDOR`, etc.).
- `dispositivos` (`sn`, `empacadora_id`, `nombre`, `rol`, `firmware`, `tipo_conexion`, `ip_address`, `port`, `ultima_conexion`): relojes biométricos; `rol` almacena el área física asignada de forma dinámica (no restringida a un ENUM fijo) y `firmware` registra la versión de firmware del equipo.
- `empleados` (`pin`, `cedula`, `nombres`, `empacadora_id`, `departamento_id`, `cargo_id`, `fecha_contratacion`, `area`, `privilege`, `password`, `card_number`, `activo`): ficha del colaborador (`pin` es clave primaria).
- `empleado_haciendas` (`pin_empleado`, `empacadora_id`, `area_autorizada`): relación **1:N** que permite múltiples haciendas y áreas autorizadas por colaborador. Al filtrar o agrupar por hacienda/empacadora o área, cruza esta tabla y usa `DISTINCT` o agregación explícita para evitar filas duplicadas.
- `marcaciones` (`id`, `pin_empleado`, `fecha_hora`, `sn_dispositivo`, `estado_verificacion`, `creado_en`): marcaciones de los biométricos (`uq_marcacion_unica` evita duplicados).
- **Módulo de RR. HH. (turnos, horarios y horas extras):**
  - `rrhh_reglas_jornada` (`id`, `compania_id`, `nombre`, `tipo_semana`, `horas_diarias`, `horas_semanales`, `tolerancia_entrada_min`, `tolerancia_salida_min`, `descontar_receso_defecto`, `activo`, `creado_en`).
  - `rrhh_horarios` (`id`, `empacadora_id`, `codigo`, `nombre`, `hora_entrada`, `hora_salida`, `cruza_medianoche`, `receso_minutos`, `descontar_receso`, `dias_semana`, `activo`, `creado_en`).
  - `rrhh_turnos` (`id`, `regla_id`, `codigo`, `nombre`, `descripcion`, `es_rotativo`, `activo`, `creado_en`) y `rrhh_turno_horarios` (`turno_id`, `horario_id`, `orden`).
  - `rrhh_asignaciones` (`id`, `ambito` IN (`'EMPLEADO'`, `'CARGO'`, `'DEPARTAMENTO'`), `pin_empleado`, `cargo_id`, `departamento_id`, `turno_id`, `horario_id`, `regla_id`, `prioridad`, `vigente_desde`, `vigente_hasta`, `activo`, `creado_en`).
- **Vistas y funciones SQL útiles:**
  - `v_marcaciones_detalle`: vista enriquecida con marcación, fecha, PIN maestro (`fn_resolver_empleado_pin`), cédula, colaborador, área operativa, departamento, cargo, dispositivo, `rol_dispositivo`, hacienda y compañía.
  - `v_empleados_autorizaciones`: vista consolidada de empleados con haciendas y áreas autorizadas.
  - `fn_pin_canonico(TEXT)` y `fn_resolver_empleado_pin(TEXT)`: funciones de equivalencia de PIN sin cruzar candidatos ambiguos.

## 3. Normalización de PINs
- Los PINs numéricos pueden venir o guardarse **sin ceros a la izquierda** (por ejemplo `'00145'` vs `'145'`) o con variantes de longitud.
- Al unir `empleados.pin`, `empleado_haciendas.pin_empleado` y `marcaciones.pin_empleado` (o filtrar por PIN), utiliza `fn_resolver_empleado_pin(...)` o normaliza los PINs numéricos sin ceros a la izquierda (`NULLIF(LTRIM(pin, '0'), '')`) para no perder coincidencias.

## 4. Lógica Operativa de Comedor (Cuadre de las 14:15)
- La franja oficial de comedor configurada en el sistema es de **11:00:00 a 14:00:00** (o la configurada en `COMEDOR` / `config.ini`).
- Cuando pidan el listado o conteo de quiénes comieron por hacienda (`empacadoras`) para el cuadre de las **14:15**:
  - Filtra `marcaciones.fecha_hora` en la fecha solicitada entre las `11:00:00` y las `14:00:00` (salvo que indiquen otro rango).
  - Si existen relojes asociados a comedor (`UPPER(dispositivos.rol) LIKE '%COMEDOR%'`), evalúa filtrarlos o priorizarlos según la consulta.
  - Normaliza los PINs, cruza con `empleados` y `empleado_haciendas` / `empacadoras` evitando duplicados por colaborador/hacienda, y entrega una tabla clara lista para cuadrar con el personal del comedor.
