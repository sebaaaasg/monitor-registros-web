"""Abre el monitor con datos ficticios, sin conectarse a ningún portal. Ejecutar: python demo.py"""
import os
import tempfile
from datetime import datetime, timedelta

carpeta = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MONITOR_CARPETA"] = carpeta.name  # antes de importar: no toca tu historial
os.environ["MONITOR_SIN_PORTAL"] = "1"

import monitor  # noqa: E402

# ID, statement, proveedor, sitio, categoría y dos revisiones: (status, [(item, esperadas, aprobadas, pendientes, rechazadas)])
REGISTROS = [
    ("1001", "ST-0001", "PROVEEDOR UNO", "SITIO001", "INFRAESTRUCTURA",
     ("Uploaded", [("Fachada", 4, 3, 1, 0), ("Tablero", 3, 3, 0, 0)]),
     ("Approved", [("Fachada", 4, 4, 0, 0), ("Tablero", 3, 3, 0, 0)])),
    ("1002", "ST-0001", "PROVEEDOR UNO", "SITIO002", "RADIO",
     ("Uploading", [("Antenas", 6, 1, 2, 0), ("Cableado", 4, 0, 1, 0)]),
     ("Uploading", [("Antenas", 6, 2, 4, 0), ("Cableado", 4, 1, 1, 0)])),
    ("1003", "ST-0002", "PROVEEDOR DOS", "SITIO003", "INFRAESTRUCTURA",
     ("Uploading", [("Fachada", 4, 1, 2, 0), ("Tablero", 3, 0, 0, 0)]),
     ("Uploading", [("Fachada", 4, 1, 1, 1), ("Tablero", 3, 0, 0, 0)])),
    ("1004", "ST-0003", "PROVEEDOR TRES", "SITIO004", "MICROONDAS",
     ("New", [("Enlace", 5, 0, 0, 0)]),
     ("New", [("Enlace", 5, 0, 0, 0)])),
]


def revision(cual):
    """Lo que habría leído el motor del portal; cual es 0 (la primera revisión) o 1 (la de hoy)."""
    resultados = {}
    for item, nombre, partner, bts, categoria, *revisiones in REGISTROS:
        status, items = revisiones[cual]
        detalles = [{
            "Nombre del item": titulo, "Imagenes cargadas": bien + espera + mal, "Imagenes esperadas": esperadas,
            "Imagenes aprobadas": bien, "Imagenes pendientes": espera, "Imagenes rechazadas": mal,
            "Items aprobados (estado 3)": int(bien == esperadas), "Items con rechazo (estado 2)": int(mal > 0),
        } for titulo, esperadas, bien, espera, mal in items]
        resultados.setdefault(nombre, {"clave": nombre.casefold(), "nombre": nombre, "estado": "OK", "completo": True,
                                       "registros": []})["registros"].append({
            "item": item, "Statement number": nombre, "Partner": partner, "BTS": bts, "Item Category": categoria,
            "Description": f"{bts} - {categoria}", "Process status": status,
            "metricas": monitor.resumir(detalles, status), "tareas": monitor.resumir_tareas(detalles)})
    return list(resultados.values())


def preparar():
    monitor.guardar_lista(sorted({registro[1] for registro in REGISTROS}))
    con = monitor.conectar()
    antes = datetime.now() - timedelta(days=5)
    monitor.procesar(con, f"{antes:%Y-%m-%d %H:%M:%S}", revision(0), 3)
    monitor.procesar(con, monitor.ahora_txt(), revision(1), 3)
    con.close()


if __name__ == "__main__":
    preparar()
    monitor.main()
