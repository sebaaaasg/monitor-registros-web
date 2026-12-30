"""Opción de omitir los aprobados. Ejecutar: python test_omitir_aprobados.py (no abre ventana ni usa el portal)."""
import asyncio

import monitor

STATUS = {"1": "Approved", "2": "New"}  # lo que muestra el portal
leidos, fallan = [], set()


async def buscar(sesion, url):
    return [{"item": i, "Item Category": f"CAT {i}", "Process status": s} for i, s in STATUS.items()]


async def leer(sesion, item):
    if item in fallan:
        raise RuntimeError("sin respuesta")
    leidos.append(item)
    # El 1 sale Approved en el portal aunque le quede un sub-ítem sin aprobar
    return [{"Nombre del item": "T", "Imagenes cargadas": 1, "Imagenes esperadas": 2, "Imagenes aprobadas": 1,
             "Imagenes pendientes": 0, "Imagenes rechazadas": 0}]


async def nada(*_):
    pass


def ciclo(motor, completo):
    """Una revisión real del motor, con el portal simulado. Devuelve los registros leídos."""
    leidos.clear()
    motor.ultimo_completo = None if completo else monitor.time.monotonic()
    asyncio.run(motor._ciclo())
    return sorted(leidos)


if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    carpeta = tempfile.TemporaryDirectory()
    base = Path(carpeta.name)
    monitor.CARPETA, monitor.DB = base, base / "m.db"
    monitor.LISTA, monitor.CONFIG = base / "lista.txt", base / "config.json"
    monitor.descargar, monitor.obtener_todos_registros, monitor.leer_resumen_imagenes = nada, buscar, leer
    monitor.url_busqueda = lambda formulario, nombre: nombre
    monitor.notificar = lambda *_: None
    monitor.guardar_lista(["ST"])

    def abrir_monitor():
        return monitor.Motor(lambda *_: None)

    def opcion(valor):
        monitor.guardar_config({**monitor.leer_config(), "omitir_aprobados": valor})

    motor = abrir_monitor()
    assert ciclo(motor, True) == ["1", "2"]
    assert ciclo(motor, True) == ["1", "2"]  # opción apagada: como siempre

    opcion(True)
    motor = abrir_monitor()
    fallan.add("1")
    assert ciclo(motor, True) == ["2"]
    fallan.clear()
    assert ciclo(motor, False) == ["1", "2"]  # al iniciar se leen todos; el que falló se reintenta
    assert ciclo(motor, False) == ["2"] and ciclo(motor, True) == ["2"]

    STATUS["2"] = "Approved"
    assert ciclo(motor, True) == ["2"]  # recién aprobado: una última lectura para guardar cómo quedó
    assert ciclo(motor, True) == [] and ciclo(motor, False) == []

    STATUS["1"], STATUS["3"] = "Uploading", "New"  # uno deja de estar aprobado y aparece otro nuevo
    assert ciclo(motor, True) == ["1", "3"]
    STATUS["1"] = "Approved"
    assert ciclo(motor, True) == ["1", "3"] and ciclo(motor, True) == ["3"]

    opcion(False)
    assert ciclo(motor, True) == ["1", "2", "3"]
    opcion(True)
    assert ciclo(abrir_monitor(), True) == ["1", "2", "3"]  # al volver a abrir, todos por igual
    print("OK")
