"""Sesión del monitor. Ejecutar: python test_sesion_monitor.py (Chromium oculto contra un portal simulado)."""
import asyncio
import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

carpeta = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MONITOR_CARPETA"] = carpeta.name  # antes de importar: no toca la sesión real

from playwright.async_api import BrowserType  # noqa: E402

import monitor  # noqa: E402

validas, vistos, abiertos = set(), [], []
portal = {"entrar": False, "caido": False, "n": 0}
abrir_real = BrowserType.launch_persistent_context


async def abrir_oculto(self, *args, **opciones):
    contexto = await abrir_real(self, *args, **{**opciones, "headless": True})
    abiertos.append(contexto)
    return contexto


class Portal(BaseHTTPRequestHandler):
    """/login espera a que la prueba permita entrar, como si el usuario resolviera el CAPTCHA."""

    def do_GET(self):
        cookie = (self.headers.get("Cookie") or "").removeprefix("SESION=")
        if portal["caido"]:
            return self.responder(500, "caído")
        if self.path == "/entrar":
            if not portal["entrar"]:
                return self.responder(403, "")
            portal["n"] += 1
            validas.add(f"s{portal['n']}")
            return self.responder(200, "", ("Set-Cookie", f"SESION=s{portal['n']}; Path=/; HttpOnly"))
        if self.path == "/login":
            return self.responder(200, "<script>setInterval(() => fetch('/entrar').then(r => {"
                                       "if (r.ok) location = '/registros/index' }), 100)</script>")
        if cookie not in validas:
            return self.responder(302, "", ("Location", "/login"))
        vistos.append(self.path)
        self.responder(200, "<form id=w0><input id=name></form>")

    def responder(self, codigo, cuerpo, *cabeceras):
        self.send_response(codigo)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for cabecera in cabeceras:
            self.send_header(*cabecera)
        self.end_headers()
        self.wfile.write(cuerpo.encode("utf-8"))

    def log_message(self, *_):
        pass


async def buscar(sesion, url):
    await monitor.descargar(sesion, monitor.PLAN_URL)
    return []


class App:
    def __init__(self):
        self.mensajes = []
        self.motor = monitor.Motor(lambda *m: self.mensajes.append(m))
        self.motor.iniciar()

    def esperar(self, condicion, que):
        limite = time.monotonic() + 20
        while not condicion():
            assert time.monotonic() < limite, (que, [m for m in self.mensajes if m[0] in ("log", "sesion")][-8:])
            time.sleep(0.05)

    def sesion(self):
        return next((v for t, v in reversed(self.mensajes) if t == "sesion"), None)

    def ciclos(self):
        return sum(t == "ciclo_fin" for t, _ in self.mensajes)


if __name__ == "__main__":
    BrowserType.launch_persistent_context = abrir_oculto
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), Portal)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    monitor.PLAN_URL = f"http://127.0.0.1:{servidor.server_address[1]}/registros/index"
    monitor.PERFIL = Path(carpeta.name) / "perfil"
    monitor.obtener_todos_registros, monitor.url_busqueda = buscar, lambda formulario, nombre: nombre
    avisos = []
    monitor.notificar = lambda *a: avisos.append(a)
    monitor.guardar_lista(["ST"])

    # Sin sesión guardada: abre el navegador, y al entrar lo cierra y revisa sin él
    app = App()
    app.esperar(lambda: app.sesion() == "login", "pedir inicio de sesión")
    assert len(abiertos) == 1 and len(avisos) == 1 and app.ciclos() == 0
    portal["entrar"] = True
    app.esperar(lambda: app.ciclos() == 1, "revisar tras iniciar sesión")
    portal["entrar"] = False
    assert app.sesion() == "ok" and app.motor.context is None
    assert [c["value"] for c in json.loads(monitor.SESION.read_text("utf-8"))["cookies"]] == ["s1"]
    app.motor.detener()

    # Al volver a abrir el monitor usa la sesión guardada
    app = App()
    app.esperar(lambda: app.ciclos() == 1, "revisar con la sesión guardada")
    assert len(abiertos) == 1

    # Portal caído: es un error, no pide iniciar sesión; al volver se recupera solo
    portal["caido"] = True
    app.motor.revisar_ahora()
    app.esperar(lambda: app.sesion() == "error", "avisar del error")
    portal["caido"] = False
    app.motor.revisar_ahora()
    app.esperar(lambda: app.ciclos() == 2 and app.sesion() == "ok", "recuperarse del error")
    assert len(abiertos) == 1

    # Ver dos registros abre un solo navegador, ya con la sesión
    app.motor.abrir_url(monitor.PLAN_URL + "?id=7")
    app.motor.abrir_url(monitor.PLAN_URL + "?id=8")
    app.esperar(lambda: {"/registros/index?id=7", "/registros/index?id=8"} <= set(vistos), "abrir los registros")
    assert len(abiertos) == 2 and len(avisos) == 1

    # La sesión caduca con los registros abiertos: se entra en otra pestaña y no se cierran
    validas.clear()
    app.motor.revisar_ahora()
    app.esperar(lambda: app.sesion() == "login", "pedir sesión otra vez")
    portal["entrar"] = True
    app.esperar(lambda: app.sesion() == "ok", "renovar la sesión")
    app.motor.revisar_ahora()
    app.esperar(lambda: app.ciclos() == 3, "seguir tras renovar la sesión")
    portal["entrar"] = False
    assert len(abiertos) == 2
    app.esperar(lambda: sorted(p.url[-4:] for p in app.motor.context.pages) == ["id=7", "id=8"], "conservar los registros")
    asyncio.run_coroutine_threadsafe(app.motor.context.close(), app.motor.loop).result(10)
    app.motor.revisar_ahora()
    app.esperar(lambda: app.ciclos() == 4, "revisar aunque se cierre el navegador")
    assert len(abiertos) == 2

    # Si el usuario cierra el navegador sin entrar, no se le vuelve a abrir hasta que lo pida
    validas.clear()
    app.motor.revisar_ahora()
    app.esperar(lambda: app.sesion() == "login", "pedir sesión")
    asyncio.run_coroutine_threadsafe(app.motor.context.close(), app.motor.loop).result(10)
    app.esperar(lambda: app.sesion() == "cerrado", "avisar que no hay sesión")
    app.motor.reprogramar()
    time.sleep(1)
    assert len(abiertos) == 3 and app.sesion() == "cerrado"
    portal["entrar"] = True
    app.motor.revisar_ahora()
    app.esperar(lambda: app.ciclos() == 5 and app.sesion() == "ok", "volver a entrar")
    portal["entrar"] = False
    assert len(abiertos) == 4
    app.motor.detener()
    assert not app.motor.hilo.is_alive()

    # Archivo de sesión dañado: se pide entrar, no se queda en error
    monitor.SESION.write_text("{", encoding="utf-8")
    app = App()
    app.esperar(lambda: app.sesion() == "login", "pedir sesión con el archivo dañado")
    app.motor.detener()
    assert not app.motor.hilo.is_alive()
    servidor.shutdown()
    servidor.server_close()
    print("OK")
