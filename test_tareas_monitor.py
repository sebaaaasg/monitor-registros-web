"""Fotos por tarea en el monitor. Ejecutar: python test_tareas_monitor.py (no abre ventana ni usa el portal)."""
import monitor


def detalle(nombre, cargadas, esperadas, aprobadas=0, pendientes=0, rechazadas=0):  # como leer_resumen_imagenes
    return {"Nombre del item": nombre, "Imagenes cargadas": cargadas, "Imagenes esperadas": esperadas,
            "Imagenes aprobadas": aprobadas, "Imagenes pendientes": pendientes, "Imagenes rechazadas": rechazadas}


def revision(detalles):
    registro = {"item": "7", "Item Category": "TORRE", "Process status": "New", "metricas": None}
    if detalles is not None:
        registro.update(metricas=monitor.resumir(detalles, "New"), tareas=monitor.resumir_tareas(detalles))
    return [{"clave": "st", "nombre": "ST", "estado": "OK", "completo": False, "registros": [registro]}]


if __name__ == "__main__":
    con = monitor.conectar(":memory:")

    def ver():
        return monitor.cargar_vista(con, ["ST"], 3)[0]["items"][0]["tareas"]

    monitor.procesar(con, "2026-12-22 10:00:00", revision(None), 3)
    assert ver() is None  # registro sin leer todavía

    monitor.procesar(con, "2026-12-22 10:10:00", revision([detalle("ITEM A", 1, 3, 1), detalle("ITEM B", 0, 2)]), 3)
    assert ver() == [
        {"nombre": "ITEM A", "cargadas": 1, "esperadas": 3, "img_aprobadas": 1, "img_pendientes": 0, "img_rechazadas": 0},
        {"nombre": "ITEM B", "cargadas": 0, "esperadas": 2, "img_aprobadas": 0, "img_pendientes": 0, "img_rechazadas": 0}]

    # Mismos totales pero en otra tarea: el detalle se actualiza igual
    monitor.procesar(con, "2026-12-22 10:20:00", revision([detalle("ITEM A", 0, 3), detalle("ITEM B", 1, 2, 1)]), 3)
    assert [t["cargadas"] for t in ver()] == [0, 1]

    monitor.procesar(con, "2026-12-22 10:30:00", revision(None), 3)  # error o ya aprobado: conserva lo último
    assert [t["cargadas"] for t in ver()] == [0, 1]
    con.close()
    print("OK")
