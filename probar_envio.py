import base64
from zk import ZK
from db import get_conn

PIN_REAL = "PON_AQUI_EL_PIN_O_CEDULA"

conn_pg = get_conn()
cur = conn_pg.cursor()

# 1. Plantillas del empleado en biometria_empleados (con respaldo a plantillas_biometricas)
cur.execute(
    """
    SELECT COALESCE(indice_slot, 0),
           COALESCE(NULLIF(TRIM(tipo_biometria), ''), COALESCE(NULLIF(TRIM(tipo), ''), 'HUELLA')),
           plantilla_raw
    FROM biometria_empleados
    WHERE TRIM(pin_empleado) = TRIM(%s)
      AND plantilla_raw IS NOT NULL
      AND TRIM(plantilla_raw) <> ''
    ORDER BY id DESC
    """,
    (PIN_REAL,),
)
tpls = cur.fetchall()

if not tpls:
    cur.execute(
        """
        SELECT COALESCE(indice_dato, 0),
               COALESCE(NULLIF(TRIM(tipo_biometria), ''), 'HUELLA'),
               plantilla_b64
        FROM plantillas_biometricas
        WHERE TRIM(pin_empleado) = TRIM(%s)
          AND plantilla_b64 IS NOT NULL
          AND TRIM(plantilla_b64) <> ''
        ORDER BY id DESC
        """,
        (PIN_REAL,),
    )
    tpls = cur.fetchall()

cur.execute("SELECT COALESCE(nombres, %s) FROM empleados WHERE TRIM(pin) = TRIM(%s) LIMIT 1;", (PIN_REAL, PIN_REAL))
row_emp = cur.fetchone()
nombre = (row_emp[0] if row_emp and row_emp[0] else PIN_REAL)[:24]

# 2. Relojes donde el empleado tiene permiso en empleado_haciendas
cur.execute(
    """
    SELECT DISTINCT d.sn, d.nombre, d.ip_address, COALESCE(d.port, 4370),
           COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK'),
           COALESCE(UPPER(TRIM(d.firmware)), '')
    FROM empleado_haciendas eh
    JOIN dispositivos d
      ON d.empacadora_id = eh.empacadora_id
     AND UPPER(TRIM(d.rol)) = UPPER(TRIM(eh.area_autorizada))
    WHERE TRIM(eh.pin_empleado) = TRIM(%s)
    ORDER BY d.nombre ASC
    """,
    (PIN_REAL,),
)
devs = cur.fetchall()
conn_pg.close()

print(f"PIN: {PIN_REAL} | Nombre: {nombre} | Plantillas en BD: {len(tpls)} | Relojes permitidos: {len(devs)}")

uid = int("".join(ch for ch in PIN_REAL if ch.isdigit()) or "1") % 65534 + 1

for sn, dev_nombre, ip, port, tipo_conn, fw in devs:
    if tipo_conn == "PUSH_ADMS":
        print(f"[PUSH_ADMS] {sn} ({dev_nombre}) -> pendiente de encolar por ADMS")
        continue
    if not ip or not str(ip).strip():
        print(f"[SIN IP] {sn} ({dev_nombre})")
        continue

    zk = ZK(str(ip).strip(), port=int(port), timeout=8)
    conn_zk = None
    try:
        conn_zk = zk.connect()
        conn_zk.set_user(uid=uid, name=nombre, privilege=0, password="", card=0, user_id=PIN_REAL)
        enviadas = 0
        for slot, tipo_bio, b64_str in tpls:
            raw = base64.b64decode(b64_str.encode("ascii"))
            conn_zk.set_template(uid=uid, fid=int(slot or 0), template=raw)
            enviadas += 1
        print(f"[PULL OK] {sn} ({dev_nombre} - {ip}) -> usuario + {enviadas} plantilla(s) enviada(s)")
    except Exception as ex:
        print(f"[PULL ERROR] {sn} ({dev_nombre} - {ip}) -> {ex}")
    finally:
        if conn_zk:
            try:
                conn_zk.disconnect()
            except Exception:
                pass