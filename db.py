# -*- coding: utf-8 -*-
import re
import ssl
import pg8000.dbapi
from config import settings

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _quote_ident(name: str) -> str:
    """Valida y entrecomilla de forma segura un identificador SQL de PostgreSQL."""
    if not name or not _IDENT_RE.match(name):
        raise ValueError(f"Nombre de base de datos no válido o inseguro: '{name}'")
    return '"' + name.replace('"', '""') + '"'


def _build_ssl_context():
    """Construye el contexto SSL para pg8000 según DB_SSL_MODE / RAILWAY_SSL_MODE."""
    mode = (settings.DB_SSL_MODE or "").strip().lower()
    if mode in ("disable", "off", "false", "0", "allow"):
        return None
    if mode in ("verify-ca", "verify-full"):
        return ssl.create_default_context()
    if mode in ("require", "prefer") or settings.RAILWAY_ENABLED:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def _connect_pg8000(database_name: str):
    """Abre conexión con pg8000 aplicando ssl_context solo cuando corresponda."""
    ssl_ctx = _build_ssl_context()
    kwargs = {
        "user": settings.DB_USER,
        "password": settings.DB_PASSWORD,
        "host": settings.DB_HOST,
        "port": settings.DB_PORT,
        "database": database_name,
    }
    if ssl_ctx is not None:
        kwargs["ssl_context"] = ssl_ctx
    return pg8000.dbapi.connect(**kwargs)


def get_conn():
    """Conexión 100% en Python puro con pg8000 utilizando los parámetros dinámicos de config."""
    return _connect_pg8000(settings.DB_NAME)


def crear_base_datos_si_no_existe():
    """Verifica y crea la base de datos usando la base por defecto 'postgres' y credenciales de configuración."""
    conn = None
    cur = None
    try:
        db_ident = _quote_ident(settings.DB_NAME)
        conn = _connect_pg8000("postgres")
        conn.autocommit = True
        cur = conn.cursor()

        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (settings.DB_NAME,))
        existe = cur.fetchone()

        if not existe:
            print(f"[DB] La base de datos '{settings.DB_NAME}' no existe. Creandola...")
            cur.execute(f"CREATE DATABASE {db_ident};")
            print("[DB] Base de datos creada con exito.")
    except Exception as e:
        print(f"[DB AVISO] Nota al verificar base de datos: {e}")
    finally:
        if cur is not None:
            cur.close()
        if conn is not None:
            conn.close()


def _crear_funciones_equivalencia_pin(cur) -> None:
    """Crea funciones SQL para resolver PIN/cédula con único candidato claro sin asumir cruces."""
    cur.execute("""
        CREATE OR REPLACE FUNCTION fn_pin_canonico(p_val TEXT)
        RETURNS TEXT
        LANGUAGE sql
        IMMUTABLE
        AS $$
            SELECT CASE
                WHEN COALESCE(BTRIM(p_val), '') = '' THEN ''
                WHEN LTRIM(BTRIM(p_val), '0') = '' THEN '0'
                ELSE LTRIM(BTRIM(p_val), '0')
            END;
        $$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION fn_resolver_empleado_pin(p_pin_marcacion TEXT)
        RETURNS TEXT
        LANGUAGE plpgsql
        STABLE
        AS $$
        DECLARE
            v_raw TEXT := COALESCE(BTRIM(p_pin_marcacion), '');
            v_canon TEXT := fn_pin_canonico(v_raw);
            v_9_primeros TEXT := CASE WHEN LENGTH(v_raw) >= 9 THEN LEFT(v_raw, 9) ELSE '' END;
            v_9_ultimos TEXT := CASE WHEN LENGTH(v_raw) >= 9 THEN RIGHT(v_raw, 9) ELSE '' END;
            v_9_finales TEXT := CASE WHEN LENGTH(v_canon) >= 9 THEN RIGHT(v_canon, 9) ELSE '' END;
            v_match TEXT;
            v_cnt INT;
        BEGIN
            IF v_raw = '' THEN
                RETURN NULL;
            END IF;

            SELECT e.pin INTO v_match
            FROM empleados e
            WHERE BTRIM(e.pin) = v_raw
               OR fn_pin_canonico(e.pin) = v_canon
            ORDER BY CASE WHEN BTRIM(e.pin) = v_raw THEN 0 ELSE 1 END, e.pin ASC
            LIMIT 1;
            IF v_match IS NOT NULL THEN
                RETURN v_match;
            END IF;

            IF v_9_primeros <> '' THEN
                SELECT COUNT(DISTINCT e.pin), MIN(e.pin)
                INTO v_cnt, v_match
                FROM empleados e
                WHERE LEFT(BTRIM(e.pin), 9) = v_9_primeros
                   OR LEFT(fn_pin_canonico(e.pin), 9) = v_9_primeros;
                IF v_cnt = 1 AND v_match IS NOT NULL THEN
                    RETURN v_match;
                END IF;
            END IF;

            IF v_9_ultimos <> '' THEN
                SELECT COUNT(DISTINCT e.pin), MIN(e.pin)
                INTO v_cnt, v_match
                FROM empleados e
                WHERE RIGHT(BTRIM(e.pin), 9) = v_9_ultimos
                   OR RIGHT(fn_pin_canonico(e.pin), 9) = v_9_ultimos;
                IF v_cnt = 1 AND v_match IS NOT NULL THEN
                    RETURN v_match;
                END IF;
            END IF;

            IF v_9_finales <> '' THEN
                SELECT COUNT(DISTINCT e.pin), MIN(e.pin)
                INTO v_cnt, v_match
                FROM empleados e
                WHERE RIGHT(fn_pin_canonico(e.pin), 9) = v_9_finales;
                IF v_cnt = 1 AND v_match IS NOT NULL THEN
                    RETURN v_match;
                END IF;
            END IF;

            RETURN NULL;
        END;
        $$;
    """)


def _crear_tablas_rrhh(cur) -> None:
    """Crea y migra las tablas del módulo de RR. HH. (reglas, horarios, turnos, asignaciones y horas extras)."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_reglas_jornada (
            id SERIAL PRIMARY KEY,
            compania_id INT REFERENCES companias(id) ON DELETE CASCADE,
            nombre VARCHAR(120) NOT NULL,
            tipo_semana SMALLINT NOT NULL DEFAULT 5 CHECK (tipo_semana IN (4, 5, 7)),
            horas_diarias NUMERIC(5, 2) NOT NULL DEFAULT 8.00 CHECK (horas_diarias > 0),
            horas_semanales NUMERIC(5, 2) NOT NULL DEFAULT 40.00 CHECK (horas_semanales > 0),
            tolerancia_entrada_min INT NOT NULL DEFAULT 10 CHECK (tolerancia_entrada_min >= 0),
            tolerancia_salida_min INT NOT NULL DEFAULT 10 CHECK (tolerancia_salida_min >= 0),
            max_horas_extras_dia NUMERIC(6, 2) NOT NULL DEFAULT 4.00 CHECK (max_horas_extras_dia >= 0),
            max_horas_extras_sem NUMERIC(6, 2) NOT NULL DEFAULT 12.00 CHECK (max_horas_extras_sem >= 0),
            max_horas_extras_qui NUMERIC(6, 2) NOT NULL DEFAULT 24.00 CHECK (max_horas_extras_qui >= 0),
            max_horas_extras_mes NUMERIC(6, 2) NOT NULL DEFAULT 48.00 CHECK (max_horas_extras_mes >= 0),
            descontar_receso_defecto BOOLEAN NOT NULL DEFAULT TRUE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)

    cur.execute("ALTER TABLE rrhh_reglas_jornada DROP CONSTRAINT IF EXISTS rrhh_reglas_jornada_tipo_semana_check;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD CONSTRAINT rrhh_reglas_jornada_tipo_semana_check CHECK (tipo_semana IN (4, 5, 7));")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS compania_id INT REFERENCES companias(id) ON DELETE CASCADE;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS tipo_semana SMALLINT NOT NULL DEFAULT 5;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS horas_diarias NUMERIC(5, 2) NOT NULL DEFAULT 8.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS horas_semanales NUMERIC(5, 2) NOT NULL DEFAULT 40.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS tolerancia_entrada_min INT NOT NULL DEFAULT 10;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS tolerancia_salida_min INT NOT NULL DEFAULT 10;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS max_horas_extras_dia NUMERIC(6, 2) NOT NULL DEFAULT 4.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS max_horas_extras_sem NUMERIC(6, 2) NOT NULL DEFAULT 12.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS max_horas_extras_qui NUMERIC(6, 2) NOT NULL DEFAULT 24.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS max_horas_extras_mes NUMERIC(6, 2) NOT NULL DEFAULT 48.00;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS descontar_receso_defecto BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS activo BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS creado_en TIMESTAMP NOT NULL DEFAULT NOW();")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_horarios (
            id SERIAL PRIMARY KEY,
            empacadora_id INT REFERENCES empacadoras(id) ON DELETE SET NULL,
            codigo VARCHAR(30) UNIQUE NOT NULL,
            nombre VARCHAR(120) NOT NULL,
            hora_entrada TIME NOT NULL,
            hora_salida TIME NOT NULL,
            cruza_medianoche BOOLEAN NOT NULL DEFAULT FALSE,
            receso_minutos INT NOT NULL DEFAULT 60 CHECK (receso_minutos >= 0),
            descontar_receso BOOLEAN NOT NULL DEFAULT TRUE,
            dias_semana VARCHAR(30) NOT NULL DEFAULT '1,2,3,4,5',
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)

    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS empacadora_id INT REFERENCES empacadoras(id) ON DELETE SET NULL;")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS cruza_medianoche BOOLEAN NOT NULL DEFAULT FALSE;")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS receso_minutos INT NOT NULL DEFAULT 60;")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS descontar_receso BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS dias_semana VARCHAR(30) NOT NULL DEFAULT '1,2,3,4,5';")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS activo BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_horarios ADD COLUMN IF NOT EXISTS creado_en TIMESTAMP NOT NULL DEFAULT NOW();")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_turnos (
            id SERIAL PRIMARY KEY,
            regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL,
            codigo VARCHAR(30) UNIQUE NOT NULL,
            nombre VARCHAR(120) NOT NULL,
            descripcion VARCHAR(255) DEFAULT '',
            es_rotativo BOOLEAN NOT NULL DEFAULT FALSE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)

    cur.execute("ALTER TABLE rrhh_turnos ADD COLUMN IF NOT EXISTS regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL;")
    cur.execute("ALTER TABLE rrhh_turnos ADD COLUMN IF NOT EXISTS descripcion VARCHAR(255) DEFAULT '';")
    cur.execute("ALTER TABLE rrhh_turnos ADD COLUMN IF NOT EXISTS es_rotativo BOOLEAN NOT NULL DEFAULT FALSE;")
    cur.execute("ALTER TABLE rrhh_turnos ADD COLUMN IF NOT EXISTS activo BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_turnos ADD COLUMN IF NOT EXISTS creado_en TIMESTAMP NOT NULL DEFAULT NOW();")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_turno_horarios (
            turno_id INT NOT NULL REFERENCES rrhh_turnos(id) ON DELETE CASCADE,
            horario_id INT NOT NULL REFERENCES rrhh_horarios(id) ON DELETE CASCADE,
            orden SMALLINT NOT NULL DEFAULT 1,
            PRIMARY KEY (turno_id, horario_id)
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_asignaciones (
            id SERIAL PRIMARY KEY,
            ambito VARCHAR(20) NOT NULL CHECK (ambito IN ('EMPLEADO', 'CARGO', 'DEPARTAMENTO')),
            pin_empleado VARCHAR(30) REFERENCES empleados(pin) ON DELETE CASCADE,
            cargo_id INT REFERENCES cargos(id) ON DELETE CASCADE,
            departamento_id INT REFERENCES departamentos(id) ON DELETE CASCADE,
            turno_id INT REFERENCES rrhh_turnos(id) ON DELETE SET NULL,
            horario_id INT REFERENCES rrhh_horarios(id) ON DELETE SET NULL,
            regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL,
            prioridad SMALLINT NOT NULL DEFAULT 10,
            vigente_desde DATE NOT NULL DEFAULT CURRENT_DATE,
            vigente_hasta DATE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT chk_rrhh_asig_objetivo CHECK (
                (ambito = 'EMPLEADO' AND pin_empleado IS NOT NULL) OR
                (ambito = 'CARGO' AND cargo_id IS NOT NULL) OR
                (ambito = 'DEPARTAMENTO' AND departamento_id IS NOT NULL)
            )
        );
    """)

    cur.execute("ALTER TABLE rrhh_asignaciones DROP CONSTRAINT IF EXISTS chk_rrhh_asig_esquema;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS horario_id INT REFERENCES rrhh_horarios(id) ON DELETE SET NULL;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS prioridad SMALLINT NOT NULL DEFAULT 10;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS vigente_desde DATE NOT NULL DEFAULT CURRENT_DATE;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS vigente_hasta DATE;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS activo BOOLEAN NOT NULL DEFAULT TRUE;")
    cur.execute("ALTER TABLE rrhh_asignaciones ADD COLUMN IF NOT EXISTS creado_en TIMESTAMP NOT NULL DEFAULT NOW();")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_rrhh_asig_emp ON rrhh_asignaciones (pin_empleado, activo);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rrhh_asig_cargo ON rrhh_asignaciones (cargo_id, activo);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rrhh_asig_dep ON rrhh_asignaciones (departamento_id, activo);")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rrhh_calculo_horas_extras (
            id SERIAL PRIMARY KEY,
            pin_empleado VARCHAR(30) NOT NULL REFERENCES empleados(pin) ON DELETE CASCADE,
            fecha DATE NOT NULL,
            periodo_tipo VARCHAR(16) NOT NULL DEFAULT 'DIARIO',
            regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL,
            horas_extras_reales NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            horas_extras_calculadas NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            horas_extras_excedentes NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            tope_aplicado NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            estado_rrhh VARCHAR(32) NOT NULL DEFAULT 'APROBADO',
            justificacion_hora_extras TEXT NOT NULL DEFAULT '',
            revisado_por VARCHAR(120),
            revisado_en TIMESTAMP,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_rrhh_he_pin_fecha_periodo UNIQUE (pin_empleado, fecha, periodo_tipo)
        );
    """)

    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS justificacion_hora_extras TEXT NOT NULL DEFAULT '';")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS horas_extras_reales NUMERIC(6, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS horas_extras_calculadas NUMERIC(6, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS horas_extras_excedentes NUMERIC(6, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS tope_aplicado NUMERIC(6, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS estado_rrhh VARCHAR(32) NOT NULL DEFAULT 'APROBADO';")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS revisado_por VARCHAR(120);")
    cur.execute("ALTER TABLE rrhh_calculo_horas_extras ADD COLUMN IF NOT EXISTS revisado_en TIMESTAMP;")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rrhh_he_pin_fecha ON rrhh_calculo_horas_extras (pin_empleado, fecha);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rrhh_he_estado ON rrhh_calculo_horas_extras (estado_rrhh, fecha);")


def _crear_tablas_biometria(cur) -> None:
    """Crea y migra la estructura de foto y plantillas biométricas (huellas y rostro) por empleado."""
    cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS foto_url TEXT;")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS biometria_empleados (
            id SERIAL PRIMARY KEY,
            pin_empleado VARCHAR(30) NOT NULL REFERENCES empleados(pin) ON DELETE CASCADE,
            tipo_biometria VARCHAR(20) NOT NULL DEFAULT 'HUELLA',
            indice_slot INT DEFAULT 0,
            plantilla_ref TEXT,
            plantilla_raw TEXT,
            origen VARCHAR(30) DEFAULT 'BIOMETRICO',
            actualizado_en TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_biometria_pin_tipo_slot UNIQUE (pin_empleado, tipo_biometria, indice_slot)
        );
    """)

    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS tipo_biometria VARCHAR(20) DEFAULT 'HUELLA';")
    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS indice_slot INT DEFAULT 0;")
    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS plantilla_ref TEXT;")
    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS plantilla_raw TEXT;")
    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS origen VARCHAR(30) DEFAULT 'BIOMETRICO';")
    cur.execute("ALTER TABLE biometria_empleados ADD COLUMN IF NOT EXISTS actualizado_en TIMESTAMP NOT NULL DEFAULT NOW();")

    cur.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'chk_biometria_tipo_valido'
                  AND conrelid = 'biometria_empleados'::regclass
            ) THEN
                ALTER TABLE biometria_empleados
                ADD CONSTRAINT chk_biometria_tipo_valido
                CHECK (tipo_biometria IN ('HUELLA', 'ROSTRO'));
            END IF;
        END
        $$;
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_biometria_emp_pin
        ON biometria_empleados (pin_empleado, tipo_biometria);
    """)


def init_db():
    crear_base_datos_si_no_existe()

    conn = get_conn()
    conn.autocommit = False
    cur = conn.cursor()

    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS companias (
                id SERIAL PRIMARY KEY,
                ruc VARCHAR(20) UNIQUE NOT NULL,
                nombre VARCHAR(150) NOT NULL,
                direccion VARCHAR(255),
                telefono VARCHAR(50),
                correo_principal VARCHAR(120),
                activa BOOLEAN DEFAULT TRUE
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS empacadoras (
                id SERIAL PRIMARY KEY,
                compania_id INT REFERENCES companias(id) ON DELETE RESTRICT,
                codigo VARCHAR(20) UNIQUE NOT NULL,
                nombre VARCHAR(100) NOT NULL,
                ubicacion VARCHAR(200),
                correo VARCHAR(120),
                encargado VARCHAR(120),
                activa BOOLEAN DEFAULT TRUE
            );
        """)

        cur.execute("ALTER TABLE empacadoras ADD COLUMN IF NOT EXISTS compania_id INT REFERENCES companias(id) ON DELETE RESTRICT;")
        cur.execute("ALTER TABLE empacadoras ADD COLUMN IF NOT EXISTS ubicacion VARCHAR(200);")
        cur.execute("ALTER TABLE empacadoras ADD COLUMN IF NOT EXISTS correo VARCHAR(120);")
        cur.execute("ALTER TABLE empacadoras ADD COLUMN IF NOT EXISTS encargado VARCHAR(120);")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS departamentos (
                id SERIAL PRIMARY KEY,
                empacadora_id INT REFERENCES empacadoras(id) ON DELETE CASCADE,
                nombre VARCHAR(100) NOT NULL,
                descripcion VARCHAR(255),
                activo BOOLEAN DEFAULT TRUE,
                CONSTRAINT uq_departamento_empacadora UNIQUE (empacadora_id, nombre)
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS cargos (
                id SERIAL PRIMARY KEY,
                empacadora_id INT REFERENCES empacadoras(id) ON DELETE SET NULL,
                departamento_id INT REFERENCES departamentos(id) ON DELETE SET NULL,
                nombre VARCHAR(120) NOT NULL,
                descripcion VARCHAR(255) DEFAULT '',
                activo BOOLEAN DEFAULT TRUE
            );
        """)

        cur.execute("ALTER TABLE cargos ADD COLUMN IF NOT EXISTS empacadora_id INT REFERENCES empacadoras(id) ON DELETE SET NULL;")
        cur.execute("ALTER TABLE cargos ADD COLUMN IF NOT EXISTS departamento_id INT REFERENCES departamentos(id) ON DELETE SET NULL;")
        cur.execute("ALTER TABLE cargos ADD COLUMN IF NOT EXISTS descripcion VARCHAR(255) DEFAULT '';")
        cur.execute("ALTER TABLE cargos ADD COLUMN IF NOT EXISTS activo BOOLEAN DEFAULT TRUE;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS dispositivos (
                sn VARCHAR(50) PRIMARY KEY,
                empacadora_id INT REFERENCES empacadoras(id),
                nombre VARCHAR(100) NOT NULL,
                rol VARCHAR(120) NOT NULL,
                firmware VARCHAR(80),
                tipo_conexion VARCHAR(20) DEFAULT 'PUSH_ADMS',
                ip_address VARCHAR(50),
                port INT DEFAULT 4370,
                ultima_conexion TIMESTAMP
            );
        """)

        cur.execute("DROP VIEW IF EXISTS v_marcaciones_detalle;")
        cur.execute("ALTER TABLE dispositivos DROP CONSTRAINT IF EXISTS dispositivos_rol_check;")
        cur.execute("ALTER TABLE dispositivos ALTER COLUMN rol TYPE VARCHAR(120);")
        cur.execute("ALTER TABLE dispositivos ADD COLUMN IF NOT EXISTS firmware VARCHAR(80);")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS empleados (
                pin VARCHAR(30) PRIMARY KEY,
                cedula VARCHAR(20),
                nombres VARCHAR(150) NOT NULL,
                empacadora_id INT REFERENCES empacadoras(id) ON DELETE RESTRICT,
                departamento_id INT REFERENCES departamentos(id) ON DELETE SET NULL,
                cargo_id INT REFERENCES cargos(id) ON DELETE SET NULL,
                fecha_contratacion DATE,
                area VARCHAR(100),
                foto_url TEXT,
                privilege INT DEFAULT 0,
                password VARCHAR(30) DEFAULT '',
                card_number VARCHAR(30) DEFAULT '',
                activo BOOLEAN DEFAULT TRUE
            );
        """)

        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS departamento_id INT REFERENCES departamentos(id) ON DELETE SET NULL;")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS cargo_id INT REFERENCES cargos(id) ON DELETE SET NULL;")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS fecha_contratacion DATE;")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS foto_url TEXT;")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS privilege INT DEFAULT 0;")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS password VARCHAR(30) DEFAULT '';")
        cur.execute("ALTER TABLE empleados ADD COLUMN IF NOT EXISTS card_number VARCHAR(30) DEFAULT '';")
        cur.execute("ALTER TABLE empleados ALTER COLUMN area DROP DEFAULT;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS empleado_haciendas (
                pin_empleado VARCHAR(30) NOT NULL REFERENCES empleados(pin) ON DELETE CASCADE,
                empacadora_id INT NOT NULL REFERENCES empacadoras(id) ON DELETE CASCADE,
                area_autorizada VARCHAR(100) DEFAULT 'GENERAL',
                PRIMARY KEY (pin_empleado, empacadora_id, area_autorizada)
            );
        """)

        cur.execute("ALTER TABLE empleado_haciendas ADD COLUMN IF NOT EXISTS area_autorizada VARCHAR(100) DEFAULT 'GENERAL';")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS marcaciones (
                id BIGSERIAL PRIMARY KEY,
                pin_empleado VARCHAR(30) NOT NULL,
                fecha_hora TIMESTAMP NOT NULL,
                sn_dispositivo VARCHAR(50) REFERENCES dispositivos(sn),
                estado_verificacion INT DEFAULT 1,
                creado_en TIMESTAMP DEFAULT NOW(),
                CONSTRAINT uq_marcacion_unica UNIQUE (pin_empleado, fecha_hora, sn_dispositivo)
            );
        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_marcaciones_fecha ON marcaciones (fecha_hora);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_marcaciones_pin_fecha ON marcaciones (pin_empleado, fecha_hora);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_marcaciones_sn ON marcaciones (sn_dispositivo);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_marcaciones_sn_fecha ON marcaciones (sn_dispositivo, fecha_hora);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_dispositivos_rol ON dispositivos (rol);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_dispositivos_empacadora ON dispositivos (empacadora_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_empleados_empacadora ON empleados (empacadora_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_empleados_departamento ON empleados (departamento_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_empleados_cargo ON empleados (cargo_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cargos_empacadora ON cargos (empacadora_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cargos_departamento ON cargos (departamento_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_empleado_haciendas_empacadora ON empleado_haciendas (empacadora_id);")

        _crear_tablas_biometria(cur)
        _crear_tablas_rrhh(cur)
        _crear_funciones_equivalencia_pin(cur)

        cur.execute("DROP VIEW IF EXISTS v_marcaciones_detalle;")
        cur.execute("""
            CREATE VIEW v_marcaciones_detalle AS
            SELECT
                m.id AS marcacion_id,
                m.fecha_hora,
                m.fecha_hora::date AS fecha,
                m.pin_empleado,
                e.pin AS pin_maestro,
                e.cedula,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS colaborador,
                COALESCE(e.activo, FALSE) AS empleado_activo,
                COALESCE(d.nombre, e.area, 'Sin Área') AS area_operativa,
                dept.nombre AS departamento,
                m.sn_dispositivo,
                COALESCE(d.nombre, m.sn_dispositivo) AS dispositivo_nombre,
                d.rol AS rol_dispositivo,
                COALESCE(d.empacadora_id, e.empacadora_id) AS empacadora_id,
                emp.codigo AS codigo_hacienda,
                COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_nombre,
                comp.nombre AS compania_nombre,
                m.estado_verificacion,
                (e.pin IS NULL) AS sin_registro_maestro,
                cg.nombre AS cargo
            FROM marcaciones m
            LEFT JOIN empleados e
                ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
            LEFT JOIN departamentos dept
                ON e.departamento_id = dept.id
            LEFT JOIN cargos cg
                ON e.cargo_id = cg.id
            LEFT JOIN dispositivos d
                ON m.sn_dispositivo = d.sn
            LEFT JOIN empacadoras emp
                ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
            LEFT JOIN companias comp
                ON emp.compania_id = comp.id;
        """)

        cur.execute("DROP VIEW IF EXISTS v_empleados_autorizaciones;")
        cur.execute("""
            CREATE VIEW v_empleados_autorizaciones AS
            SELECT
                e.pin,
                e.cedula,
                e.nombres,
                COALESCE(e.area, 'Sin área') AS area,
                dept.nombre AS departamento,
                e.activo,
                e.empacadora_id AS empacadora_principal_id,
                emp_base.codigo AS codigo_hacienda_principal,
                emp_base.nombre AS hacienda_principal,
                comp.nombre AS compania_nombre,
                STRING_AGG(
                    DISTINCT CONCAT('[', e_hac.codigo, '] ', e_hac.nombre),
                    ', ' ORDER BY CONCAT('[', e_hac.codigo, '] ', e_hac.nombre)
                ) AS haciendas_autorizadas,
                STRING_AGG(
                    DISTINCT CONCAT(e_hac.codigo, ':', eh.area_autorizada),
                    ', ' ORDER BY CONCAT(e_hac.codigo, ':', eh.area_autorizada)
                ) AS areas_autorizadas,
                cg.nombre AS cargo,
                e.fecha_contratacion
            FROM empleados e
            LEFT JOIN departamentos dept
                ON e.departamento_id = dept.id
            LEFT JOIN cargos cg
                ON e.cargo_id = cg.id
            LEFT JOIN empacadoras emp_base
                ON e.empacadora_id = emp_base.id
            LEFT JOIN companias comp
                ON emp_base.compania_id = comp.id
            LEFT JOIN empleado_haciendas eh
                ON e.pin = eh.pin_empleado
            LEFT JOIN empacadoras e_hac
                ON eh.empacadora_id = e_hac.id
            GROUP BY
                e.pin,
                e.cedula,
                e.nombres,
                e.area,
                dept.nombre,
                e.activo,
                e.empacadora_id,
                emp_base.codigo,
                emp_base.nombre,
                comp.nombre,
                cg.nombre,
                e.fecha_contratacion;
        """)

        cur.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rrhhconsulta_ia') THEN
                    GRANT SELECT ON v_marcaciones_detalle, v_empleados_autorizaciones TO rrhhconsulta_ia;
                    GRANT SELECT ON biometria_empleados, rrhh_reglas_jornada, rrhh_horarios, rrhh_turnos, rrhh_turno_horarios, rrhh_asignaciones, rrhh_calculo_horas_extras TO rrhhconsulta_ia;
                END IF;
            END
            $$;
        """)

        conn.commit()
        print("[DB] Estructura, índices, biometría, RR.HH., equivalencia de PIN y vistas inicializados correctamente.")
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()