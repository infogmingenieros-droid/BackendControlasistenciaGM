import os
import pymysql

env_path = os.path.join(os.getcwd(), ".env")
env = {}
if os.path.exists(env_path):
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()

conn = pymysql.connect(
    host=env.get("DB_HOST"),
    port=env.get("DB_PORT"),
    user=env.get("DB_USER"),
    password=env.get("DB_PASSWORD"),
    db=env.get("DB_NAME"),
    connect_timeout=10,
)
cur = conn.cursor()
cur.execute("SHOW TABLES")
print("TABLES:", cur.fetchall())
try:
    cur.execute("DESCRIBE registros_asistencia")
    print("REGISTROS COLS:", cur.fetchall())
except Exception as e:
    print("DESCRIBE registros_asistencia ERROR:", e)
try:
    cur.execute("SHOW CREATE TABLE registros_asistencia")
    print("REGISTROS CREATE:", cur.fetchone())
except Exception as e:
    print("SHOW CREATE ERROR:", e)
try:
    cur.execute("DESCRIBE sesiones_asistencia")
    print("SESIONES COLS:", cur.fetchall())
except Exception as e:
    print("DESCRIBE sesiones_asistencia ERROR:", e)
conn.close()
