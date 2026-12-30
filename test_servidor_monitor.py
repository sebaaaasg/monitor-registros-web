"""Servidor web del monitor. Ejecutar: python test_servidor_monitor.py (no abre ventana ni usa el portal)."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

carpeta = tempfile.TemporaryDirectory()
os.environ["MONITOR_CARPETA"] = carpeta.name  # antes de importar: no toca la configuración real

import monitor  # noqa: E402


def pedir(puerto, metodo, ruta, cuerpo=None, **cabeceras):
    con = HTTPConnection("127.0.0.1", puerto, timeout=5)
    con.request(metodo, ruta, cuerpo, {k.replace("_", "-"): v for k, v in cabeceras.items()})
    res = con.getresponse()
    texto = res.read().decode("utf-8")
    con.close()
    return res.status, texto


def probar_app():
    """Botones de la app: el motor no se inicia, solo se anota lo que se le pide."""
    monitor.guardar_lista(["A"])
    salida = sys.stdout, sys.stderr
    app = monitor.Monitor()
    sys.stdout, sys.stderr = salida
    pedidos = []
    for nombre in ("revisar_ahora", "pausar", "abrir_portal", "abrir_url", "reprogramar"):
        setattr(app.motor, nombre, lambda *a, n=nombre: pedidos.append((n, *a)))
    os.environ["MONITOR_SIN_PORTAL"] = "1"
    servidor = monitor.crear_servidor(lambda: app.publicado, lambda: app.cola.put(("config", None)), 0, app.rutas())
    puerto = servidor.server_address[1]
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    hilo = threading.Thread(target=app.atender, daemon=True)
    hilo.start()

    def leer(ruta):
        estado, texto = pedir(puerto, "GET", ruta)
        return estado, json.loads(texto)

    def enviar(ruta, cuerpo, tipo="application/json", **cabeceras):
        cuerpo = cuerpo if isinstance(cuerpo, str) else json.dumps(cuerpo)
        return pedir(puerto, "POST", ruta, cuerpo.encode("utf-8"), Content_Type=tipo, **cabeceras)[0]

    def esperar(condicion):
        limite = time.monotonic() + 10
        while not condicion():
            assert time.monotonic() < limite, "la app no procesó el pedido"
            time.sleep(0.02)

    # Otra web abierta en el navegador no puede usar los botones ni leer la lista
    for ruta in (r[5:] for r in app.rutas() if r.startswith("POST ")):
        assert enviar(ruta, "{}", tipo="text/plain") == 415, ruta
        assert enviar(ruta, "{}", Host="ajeno.com") == 403, ruta
        assert enviar(ruta, "[]") == 400 and enviar(ruta, "") == 400, ruta
    assert pedir(puerto, "GET", "/opciones", Host="ajeno.com")[0] == 403
    assert pedidos == [] and monitor.leer_lista() == ["A"]

    # Lista: más larga que el límite anterior de 1000 bytes; solo revisa si hay statements nuevos
    muchos = [f"Statement ñ {i}" for i in range(300)]
    assert enviar("/lista", {"texto": "\n".join(["A", *muchos, "A", ""])}) == 200
    assert monitor.leer_lista() == ["A", *muchos] and pedidos == [("revisar_ahora",)]
    esperar(lambda: len(leer("/datos")[1]["filas"]) == 301)
    assert enviar("/lista", {"texto": "A"}) == 200 and len(pedidos) == 1
    assert enviar("/lista", {"texto": 5}) == 400 and monitor.leer_lista() == ["A"]

    # Configuración: se rechaza entera si algo no vale, y no pisa lo que no se edita ahí
    opciones = leer("/opciones")[1]
    buena = {**{k: opciones["config"][k] for k in (*opciones["limites"], "avisos", "notificar_windows")},
             "dias_estancado": 7, "omitir": [" pozo ", ""]}
    antes = monitor.leer_config()
    for malo in ({"paralelo": 9}, {"paralelo": 0}, {"dias_estancado": "7"}, {"dias_estancado": None}, {"omitir": "pozo"},
                 {"omitir": [1]}, {"avisos": {}}, {"avisos": {**buena["avisos"], "status": 1}}, {"notificar_windows": None}):
        assert enviar("/config", {**buena, **malo}) == 400, malo
    assert monitor.leer_config() == antes and ("reprogramar",) not in pedidos
    assert enviar("/config", buena) == 200
    assert monitor.leer_config() == {**antes, "dias_estancado": 7, "omitir": ["pozo"]}
    esperar(lambda: ("reprogramar",) in pedidos and leer("/datos")[1]["dias_estancado"] == 7)

    # Portal y pausa
    pedidos.clear()
    for malo in ({"item": "1&x=2"}, {"item": 12}, {"item": ""}, {}):
        assert enviar("/abrir", malo) == 400, malo
    assert enviar("/abrir", {"item": "12"}) == 200 and pedidos == [("abrir_url", monitor.url_detalle("12"))]
    assert enviar("/pausar", {"activo": 1}) == 400
    assert enviar("/pausar", {"activo": True}) == 200 and pedidos[-1] == ("pausar", True)
    esperar(lambda: leer("/estado")[1]["pausado"])

    # Novedades: una o todas
    con = monitor.conectar()
    con.executemany("INSERT INTO eventos (ts, clave, tipo, detalle) VALUES ('2026-12-22 10:00:00', 'a', 'fotos', ?)", "123")
    con.commit()
    con.close()
    sin_ver = lambda: sum(not e["visto"] for e in leer("/datos")[1]["eventos"])  # noqa: E731
    app.cola.put(("recargar", None))
    esperar(lambda: sin_ver() == 3)
    assert enviar("/vistas", {"id": "1"}) == 400 and enviar("/vistas", {"id": 1}) == 200
    esperar(lambda: sin_ver() == 2)
    assert enviar("/vistas", {}) == 200
    esperar(lambda: sin_ver() == 0)

    # Una revisión: avance, resumen y actividad (solo lo nuevo)
    escritos = leer("/estado")[1]["escritos"]
    app.cola.put(("ciclo_inicio", {"total": 4, "completo": True}))
    app.cola.put(("progreso", (3, 4)))
    app.cola.put(("log", "hola\n"))
    esperar(lambda: leer("/estado")[1]["escritos"] == escritos + 1)
    estado = leer(f"/estado?desde={escritos}")[1]
    assert estado["actividad"] == ["hola\n"] and estado["progreso"] == {"hechos": 3, "total": 4, "completo": True}
    app.cola.put(("ciclo_fin", {"eventos": [], "duracion": 90, "errores": 1, "completo": True, "total": 4}))
    esperar(lambda: leer("/estado")[1]["progreso"] is None)
    resumen = leer("/estado")[1]["ultima_revision"]
    assert (resumen["minutos"], resumen["novedades"], resumen["errores"]) == (1.5, 0, 1)
    app.cola.put(("ciclo_inicio", {"total": 4, "completo": False}))
    app.cola.put(("sesion", "verificando"))  # la sesión caducó a mitad de la revisión
    esperar(lambda: leer("/estado")[1]["sesion"]["clave"] == "verificando")
    assert leer("/estado")[1]["progreso"] is None
    assert leer("/estado?desde=x")[0] == 400

    app.fin = True
    hilo.join(5)
    assert not hilo.is_alive()
    servidor.shutdown()
    servidor.server_close()


def probar_libreria_faltante():
    """Con pythonw no hay consola: si falta una librería, tiene que salir el aviso."""
    codigo = """
import ctypes, sys
sys.executable, sys.modules["scrapling"] = "pythonw.exe", None
ctypes.windll.user32.MessageBoxW = lambda *a: print(a[1])
import monitor"""
    r = subprocess.run([sys.executable, "-c", codigo], cwd=Path(__file__).parent, capture_output=True, text=True)
    assert r.returncode == 1 and "scrapling" in r.stdout and "pip install -r requirements.txt" in r.stdout, r


def probar_ultima_consulta():
    """«Usar la última consulta» lee las del gestor de registros, que es otra carpeta."""
    assert monitor.CONSULTAS == Path(__file__).resolve().parents[1] / "gestor-registros-web" / "resultados"
    monitor.CONSULTAS = Path(carpeta.name) / "resultados"
    (monitor.CONSULTAS / "consulta_1").mkdir(parents=True)
    (monitor.CONSULTAS / "consulta_1" / "statements.txt").write_text("S1\nS2", encoding="utf-8")
    assert monitor.Monitor.ultima_consulta(None, None) == {"nombre": "consulta_1", "lista": ["S1", "S2"]}


if __name__ == "__main__":
    probar_libreria_faltante()
    probar_ultima_consulta()
    cambios = []
    servidor = monitor.crear_servidor(lambda: {"filas": ["ñ"]}, lambda: cambios.append(1), 0)
    puerto = servidor.server_address[1]
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    def intervalo(cuerpo, tipo="application/json", **cabeceras):
        return pedir(puerto, "POST", "/intervalo", cuerpo, Content_Type=tipo, **cabeceras)[0]

    assert servidor.server_address[0] == "127.0.0.1"
    estado, html = pedir(puerto, "GET", "/")
    assert estado == 200 and "Monitor en vivo" in html
    assert json.loads(pedir(puerto, "GET", "/datos")[1]) == {"filas": ["ñ"], "intervalo_min": 20,
                                                             "omitir_aprobados": False}
    assert pedir(puerto, "GET", "/../monitor.py")[0] == 404

    monitor.guardar_config({**monitor.leer_config(), "paralelo": 2})
    assert intervalo('{"minutos": 45}') == 200
    assert monitor.leer_config()["intervalo_min"] == 45 and monitor.leer_config()["paralelo"] == 2
    assert json.loads(pedir(puerto, "GET", "/datos")[1])["intervalo_min"] == 45
    assert intervalo('{"minutos": 5}') == 200 and intervalo('{"minutos": 240}') == 200
    assert len(cambios) == 3

    for malo in ('{"minutos": 4}', '{"minutos": 241}', '{"minutos": "30"}', '{"minutos": 7.5}',
                 '{"minutos": true}', '{}', '[]', 'x', ''):
        assert intervalo(malo) == 400, malo
    # Otra web abierta en el navegador: ni cambia el intervalo ni lee los datos
    assert intervalo('{"minutos": 30}', tipo="text/plain") == 415
    assert intervalo('{"minutos": 30}', Host="ajeno.com") == 403
    assert pedir(puerto, "GET", "/datos", Host=f"ajeno.com:{puerto}")[0] == 403
    assert monitor.leer_config()["intervalo_min"] == 240 and len(cambios) == 3

    def omitir(cuerpo, **cabeceras):
        return pedir(puerto, "POST", "/omitir-aprobados", cuerpo, Content_Type="application/json", **cabeceras)[0]

    assert omitir('{"activo": true}') == 200 and len(cambios) == 4
    assert json.loads(pedir(puerto, "GET", "/datos")[1])["omitir_aprobados"] is True
    assert monitor.leer_config()["intervalo_min"] == 240  # no pisa lo demás
    for malo in ('{"activo": 1}', '{"activo": "true"}', '{"minutos": 30}', '[]', ''):
        assert omitir(malo) == 400, malo
    assert omitir('{"activo": false}', Host="ajeno.com") == 403
    assert monitor.leer_config()["omitir_aprobados"] is True and len(cambios) == 4

    try:
        monitor.crear_servidor(dict, dict, puerto)
        raise AssertionError("dos servidores en el mismo puerto")
    except OSError:
        pass
    servidor.shutdown()
    servidor.server_close()
    probar_app()
    print("OK")
