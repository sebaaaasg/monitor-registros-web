"""Monitor de statements: revisa el portal cada cierto tiempo, guarda el historial en SQLite,
detecta los cambios y los muestra en su propia ventana. Se abre con Abrir_Monitor.bat.
"""
import asyncio
import base64
import ctypes
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter, deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit
from xml.sax.saxutils import escape

from portal import (
    PLAN_URL,
    RUTA_DETALLE,
    descargar,
    descartar_por_categoria,
    leer_resumen_imagenes,
    obtener_todos_registros,
    url_busqueda,
    valores_unicos,
)


# ======================================================================
# Motor del monitor de statements: revisa el portal cada cierto tiempo, guarda el historial
# en SQLite y detecta los cambios (fotos nuevas, rechazos, cambios de status, etc.).
# ======================================================================

BASE = Path(__file__).resolve().parent
CARPETA = Path(os.environ.get("MONITOR_CARPETA") or BASE / "monitor")
DB = CARPETA / "monitor.db"
LISTA = CARPETA / "statements_seguimiento.txt"
CONFIG = CARPETA / "config.json"
LOG = CARPETA / "actividad.log"
SESION = CARPETA / "sesion.json"  # cookies del portal: dan acceso a la cuenta, no compartir
PLANTILLA_DASHBOARD = BASE / "monitor_dashboard.html"
# Perfil propio: Chromium no abre dos veces el mismo perfil, así el monitor no bloquea la app principal.
PERFIL = BASE / "perfil_monitor"
CONSULTAS = BASE.parent / "gestor-registros-web" / "resultados"  # para «Usar la última consulta»
PUERTO = 8765
LIMITES = {  # ajuste -> (nombre, mínimo, máximo)
    "intervalo_min": ("Revisar cada (minutos)", 5, 240),
    "refresco_completo_min": ("Búsqueda completa cada (minutos)", 15, 1440),
    "dias_estancado": ("Avisar sin avance tras (días)", 1, 60),
    "paralelo": ("Peticiones simultáneas al portal", 1, 8),
}
MANTENER_SESION_S = 5 * 60  # petición liviana entre revisiones para que la sesión no caduque

TIPOS_EVENTO = {
    "rechazo": "Rechazo",
    "status": "Cambio de status",
    "fotos": "Fotos nuevas",
    "aprobadas": "Aprobadas",
    "completo": "Completo",
    "nuevo": "Nuevo registro",
    "estancado": "Sin avance",
}
CONFIG_DEFECTO = {
    "intervalo_min": 20,
    "refresco_completo_min": 60,
    "dias_estancado": 3,
    "paralelo": 4,
    "omitir": [],
    "omitir_aprobados": False,
    "avisos": dict.fromkeys(TIPOS_EVENTO, True),
    "notificar_windows": True,
}
APROBADO = "Approved"  # Process status del portal
METRICAS = ("process_status", "paneles", "paneles_aprobados", "paneles_rechazo", "cargadas",
            "esperadas", "img_aprobadas", "img_pendientes", "img_rechazadas")
PLANTILLA_LISTA = "# Statements a vigilar, uno por línea. Las líneas que empiezan con # se ignoran.\n"


def ahora_txt():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def url_detalle(item):
    return urljoin(PLAN_URL, RUTA_DETALLE) + f"?id={item}"


# ==========================================
# CONFIGURACION Y LISTA DE SEGUIMIENTO
# ==========================================

def leer_config():
    config = json.loads(json.dumps(CONFIG_DEFECTO))
    try:
        guardado = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        guardado = {}
    for clave, valor in guardado.items():
        if clave == "avisos" and isinstance(valor, dict):
            config["avisos"].update(valor)
        elif clave in config:
            config[clave] = valor
    return config


def guardar_config(config):
    CARPETA.mkdir(exist_ok=True)
    CONFIG.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")


def leer_lista():
    if not LISTA.exists():
        return []
    lineas = [linea for linea in LISTA.read_text(encoding="utf-8-sig").splitlines()
              if not linea.lstrip().startswith("#")]
    return valores_unicos("\n".join(lineas))


def guardar_lista(valores):
    CARPETA.mkdir(exist_ok=True)
    LISTA.write_text(PLANTILLA_LISTA + "\n".join(valores) + "\n", encoding="utf-8")


# ==========================================
# BASE DE DATOS
# ==========================================

ESQUEMA = """
CREATE TABLE IF NOT EXISTS statements (
    clave TEXT PRIMARY KEY, nombre TEXT, estado TEXT, primer_visto TEXT,
    ultimo_chequeo TEXT, ultimo_cambio TEXT, aviso_estancado INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY, clave TEXT, statement_portal TEXT, partner TEXT, bts TEXT,
    categoria TEXT, descripcion TEXT, start_at TEXT, process_status TEXT,
    activo INTEGER DEFAULT 1, primer_visto TEXT, ultimo_chequeo TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS items_clave ON items(clave);
CREATE TABLE IF NOT EXISTS fotos (
    item_id TEXT, ts TEXT, process_status TEXT, paneles INTEGER, paneles_aprobados INTEGER,
    paneles_rechazo INTEGER, cargadas INTEGER, esperadas INTEGER, img_aprobadas INTEGER,
    img_pendientes INTEGER, img_rechazadas INTEGER);
CREATE INDEX IF NOT EXISTS fotos_item ON fotos(item_id, ts);
CREATE TABLE IF NOT EXISTS tareas (item_id TEXT PRIMARY KEY, detalle TEXT);
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, clave TEXT, item_id TEXT, tipo TEXT,
    detalle TEXT, visto INTEGER DEFAULT 0);
"""


def conectar(ruta=None):
    ruta = Path(ruta or DB)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(ruta, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(ESQUEMA)
    return con


def ultimas_fotos(con, antes_de=None, primera_desde=None):
    """item_id -> foto (dict). Por defecto la última; con antes_de, la última anterior a esa hora;
    con primera_desde, la primera desde esa hora."""
    if primera_desde:
        sub, args = "SELECT item_id, MIN(rowid) r FROM fotos WHERE ts >= ? GROUP BY item_id", (primera_desde,)
    elif antes_de:
        sub, args = "SELECT item_id, MAX(rowid) r FROM fotos WHERE ts < ? GROUP BY item_id", (antes_de,)
    else:
        sub, args = "SELECT item_id, MAX(rowid) r FROM fotos GROUP BY item_id", ()
    consulta = f"SELECT f.* FROM fotos f JOIN ({sub}) u ON f.rowid = u.r"
    return {fila["item_id"]: dict(fila) for fila in con.execute(consulta, args)}


def items_por_clave(con):
    """Registros conocidos (activos) de cada statement, con las mismas claves que extrae el portal."""
    conocidos = {}
    for fila in con.execute("SELECT * FROM items WHERE activo = 1 ORDER BY rowid"):
        conocidos.setdefault(fila["clave"], []).append({
            "item": fila["item_id"], "Statement number": fila["statement_portal"],
            "Partner": fila["partner"], "BTS": fila["bts"], "Item Category": fila["categoria"],
            "Description": fila["descripcion"], "Start at": fila["start_at"],
            "Process status": fila["process_status"],
        })
    return conocidos


def resumir(detalles, status):
    """Totales de un registro (ID) a partir de sus sub-ítems de leer_resumen_imagenes."""
    def suma(columna):
        return sum(int(detalle.get(columna) or 0) for detalle in detalles)
    return {
        "process_status": status or "",
        "paneles": len(detalles),
        "paneles_aprobados": suma("Items aprobados (estado 3)"),
        "paneles_rechazo": suma("Items con rechazo (estado 2)"),
        "cargadas": suma("Imagenes cargadas"),
        "esperadas": suma("Imagenes esperadas"),
        "img_aprobadas": suma("Imagenes aprobadas"),
        "img_pendientes": suma("Imagenes pendientes"),
        "img_rechazadas": suma("Imagenes rechazadas"),
    }


def resumir_tareas(detalles):
    """Fotos de cada tarea (sub-ítem) de un registro, con los nombres de columna de los totales."""
    return [{
        "nombre": d["Nombre del item"], "cargadas": d["Imagenes cargadas"], "esperadas": d["Imagenes esperadas"],
        "img_aprobadas": d["Imagenes aprobadas"], "img_pendientes": d["Imagenes pendientes"],
        "img_rechazadas": d["Imagenes rechazadas"],
    } for d in detalles]


def terminado(m):
    return bool(m) and m["esperadas"] > 0 and m["img_aprobadas"] >= m["esperadas"] \
        and m["paneles_aprobados"] >= m["paneles"]


def comparar(u, m, etiqueta):
    """Eventos entre la foto anterior (u) y la nueva (m) de un registro."""
    cambios = []
    if (u["process_status"] or "") != (m["process_status"] or ""):
        cambios.append(("status", f"{etiqueta}: {u['process_status'] or '—'} → {m['process_status'] or '—'}"))
    rechazadas = m["img_rechazadas"] - u["img_rechazadas"]
    if rechazadas > 0:
        cambios.append(("rechazo", f"{etiqueta}: +{rechazadas} foto(s) rechazada(s)"))
    elif m["paneles_rechazo"] > u["paneles_rechazo"]:
        cambios.append(("rechazo", f"{etiqueta}: sub-ítem marcado con rechazo"))
    cargadas = m["cargadas"] - u["cargadas"]
    if cargadas > 0:
        cambios.append(("fotos", f"{etiqueta}: +{cargadas} foto(s) cargada(s) ({m['cargadas']}/{m['esperadas']})"))
    completo = terminado(m) and not terminado(u)
    aprobadas = m["img_aprobadas"] - u["img_aprobadas"]
    if aprobadas > 0 and not completo:
        cambios.append(("aprobadas", f"{etiqueta}: +{aprobadas} aprobada(s) ({m['img_aprobadas']}/{m['esperadas']})"))
    if completo:
        cambios.append(("completo", f"{etiqueta}: 100% aprobado"))
    return cambios


def procesar(con, ts, resultados, dias_estancado):
    """Guarda una revisión y devuelve los eventos nuevos [(ts, clave, item, tipo, detalle)].
    La primera vez que se ve un statement o un registro solo se registra la línea base."""
    eventos = []
    previos_st = {fila["clave"]: dict(fila) for fila in con.execute("SELECT * FROM statements")}
    previos_it = {fila["item_id"]: dict(fila) for fila in con.execute("SELECT * FROM items")}
    ultimas = ultimas_fotos(con)

    for res in resultados:
        clave = res["clave"]
        antes = previos_st.get(clave)
        if res["estado"] == "ERROR":
            continue
        cambio = False
        if antes is None:
            con.execute("INSERT INTO statements VALUES (?, ?, ?, ?, ?, ?, 0)",
                        (clave, res["nombre"], res["estado"], ts, ts, ts))
        else:
            if antes["estado"] != res["estado"]:
                cambio = True
                if antes["estado"] == "NO CREADO":
                    eventos.append((ts, clave, None, "nuevo", "El statement ya tiene registros en el portal"))
            con.execute("UPDATE statements SET nombre = ?, estado = ?, ultimo_chequeo = ? WHERE clave = ?",
                        (res["nombre"], res["estado"], ts, clave))
        vistos = set()
        for reg in res["registros"]:
            item = reg["item"]
            vistos.add(item)
            etiqueta = reg.get("Item Category") or f"ID {item}"
            datos = (clave, reg.get("Statement number", ""), reg.get("Partner", ""), reg.get("BTS", ""),
                     reg.get("Item Category", ""), reg.get("Description", ""), reg.get("Start at", ""),
                     reg.get("Process status", ""))
            if item not in previos_it:
                con.execute("INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                            (item, *datos, ts, ts, reg.get("error")))
                if antes is not None and antes["estado"] == "OK":
                    eventos.append((ts, clave, item, "nuevo", f"Nuevo registro: {etiqueta}"))
                    cambio = True
            else:
                con.execute("""UPDATE items SET clave = ?, statement_portal = ?, partner = ?, bts = ?,
                               categoria = ?, descripcion = ?, start_at = ?, process_status = ?,
                               activo = 1, ultimo_chequeo = ?, error = ? WHERE item_id = ?""",
                            (*datos, ts, reg.get("error"), item))
            m = reg.get("metricas")
            if m is None:
                continue
            con.execute("INSERT OR REPLACE INTO tareas VALUES (?, ?)",
                        (item, json.dumps(reg["tareas"], ensure_ascii=False)))
            u = ultimas.get(item)
            if u is None or any(u[k] != m[k] for k in METRICAS):
                con.execute(f"INSERT INTO fotos (item_id, ts, {', '.join(METRICAS)}) VALUES "
                            f"(?, ?, {', '.join('?' * len(METRICAS))})", (item, ts, *(m[k] for k in METRICAS)))
                if u is not None:
                    cambio = True
                    eventos.extend((ts, clave, item, tipo, detalle) for tipo, detalle in comparar(u, m, etiqueta))
            ultimas[item] = m
        if res["completo"]:  # la búsqueda es completa: lo que no apareció ya no está en el portal
            for fila in con.execute("SELECT item_id FROM items WHERE clave = ? AND activo = 1", (clave,)).fetchall():
                if fila["item_id"] not in vistos:
                    con.execute("UPDATE items SET activo = 0 WHERE item_id = ?", (fila["item_id"],))
        if cambio:
            con.execute("UPDATE statements SET ultimo_cambio = ?, aviso_estancado = 0 WHERE clave = ?", (ts, clave))

    # Statements sin avance: un aviso al cruzar el límite, que se rearma cuando vuelven a moverse.
    limite = (datetime.fromisoformat(ts) - timedelta(days=dias_estancado)).strftime("%Y-%m-%d %H:%M:%S")
    claves = [res["clave"] for res in resultados]
    for clave in claves:
        fila = con.execute("SELECT * FROM statements WHERE clave = ?", (clave,)).fetchone()
        if not fila or fila["estado"] != "OK" or fila["aviso_estancado"] or fila["ultimo_cambio"] > limite:
            continue
        items = [r["item_id"] for r in con.execute("SELECT item_id FROM items WHERE clave = ? AND activo = 1", (clave,))]
        if items and all(terminado(ultimas.get(item)) for item in items):
            continue
        dias = (datetime.fromisoformat(ts) - datetime.fromisoformat(fila["ultimo_cambio"])).days
        eventos.append((ts, clave, None, "estancado", f"Sin avance desde hace {dias} día(s)"))
        con.execute("UPDATE statements SET aviso_estancado = 1 WHERE clave = ?", (clave,))

    con.executemany("INSERT INTO eventos (ts, clave, item_id, tipo, detalle) VALUES (?, ?, ?, ?, ?)", eventos)
    con.commit()
    return eventos


def cargar_vista(con, lista, dias_estancado):
    """Una fila por statement de la lista, con sus registros y los avances del día."""
    ahora = datetime.now()
    hoy = ahora.strftime("%Y-%m-%d 00:00:00")
    st = {fila["clave"]: dict(fila) for fila in con.execute("SELECT * FROM statements")}
    por_clave = {}
    for fila in con.execute("SELECT * FROM items WHERE activo = 1 ORDER BY categoria, item_id"):
        por_clave.setdefault(fila["clave"], []).append(dict(fila))
    ultimas = ultimas_fotos(con)
    base = {**ultimas_fotos(con, primera_desde=hoy), **ultimas_fotos(con, antes_de=hoy)}
    cambio_item = dict(con.execute("SELECT item_id, MAX(ts) FROM fotos GROUP BY item_id").fetchall())
    novedades = Counter(fila[0] for fila in con.execute("SELECT clave FROM eventos WHERE visto = 0"))
    tareas = dict(con.execute("SELECT item_id, detalle FROM tareas").fetchall())
    filas = []
    for nombre in lista:
        clave = nombre.casefold()
        s = st.get(clave) or {}
        items = []
        for it in por_clave.get(clave, []):
            m = ultimas.get(it["item_id"]) or {}
            b = base.get(it["item_id"]) or m
            items.append({**it, "m": m, "terminado": terminado(m),
                          "tareas": json.loads(tareas.get(it["item_id"], "null")),  # None: aún no leídas
                          "hoy_fotos": m.get("cargadas", 0) - b.get("cargadas", 0),
                          "hoy_aprob": m.get("img_aprobadas", 0) - b.get("img_aprobadas", 0),
                          "ultimo_cambio": cambio_item.get(it["item_id"])})
        totales = {k: sum(i["m"].get(k, 0) for i in items)
                   for k in ("cargadas", "esperadas", "img_aprobadas", "img_rechazadas", "img_pendientes", "paneles")}
        estado = s.get("estado", "PENDIENTE")
        completo = bool(items) and all(i["terminado"] for i in items)
        dias = None
        if estado == "OK" and not completo and s.get("ultimo_cambio"):
            dias = (ahora - datetime.fromisoformat(s["ultimo_cambio"])).days
        filas.append({
            "clave": clave, "nombre": nombre, "estado": estado, "items": items, "totales": totales,
            "status": Counter(i["process_status"] or "—" for i in items),
            "partners": sorted({i["partner"] for i in items if i["partner"]}),
            "bts": sorted({i["bts"] for i in items if i["bts"]}),
            "hoy_fotos": sum(i["hoy_fotos"] for i in items),
            "hoy_aprob": sum(i["hoy_aprob"] for i in items),
            "ultimo_cambio": s.get("ultimo_cambio"), "ultimo_chequeo": s.get("ultimo_chequeo"),
            "dias_sin_cambio": dias, "estancado": dias is not None and dias >= dias_estancado,
            "completo": completo, "novedades": novedades[clave],
        })
    return filas


def cargar_eventos(con, limite=1000):
    return [dict(fila) for fila in con.execute(
        """SELECT e.*, COALESCE(s.nombre, e.clave) AS nombre FROM eventos e
           LEFT JOIN statements s ON s.clave = e.clave ORDER BY e.id DESC LIMIT ?""", (limite,))]


# ==========================================
# SERVIDOR WEB (solo esta PC)
# ==========================================

class ServidorWeb(ThreadingHTTPServer):
    allow_reuse_address = False  # en Windows permitiría dos monitores en el mismo puerto


def crear_servidor(leer_datos, al_cambiar, puerto=PUERTO, rutas=None):
    """Página del monitor en 127.0.0.1. Las funciones se llaman desde los hilos del servidor.
    rutas: "GET /x" o "POST /x" -> función(dict) que devuelve el JSON; ValueError es un pedido no válido."""
    rutas = rutas or {}

    class Pagina(BaseHTTPRequestHandler):
        def responder(self, codigo, cuerpo, tipo="application/json"):
            cuerpo = cuerpo.encode("utf-8")
            self.send_response(codigo)
            self.send_header("Content-Type", f"{tipo}; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cuerpo)

        def error(self, codigo, texto):
            self.responder(codigo, json.dumps({"error": texto}, ensure_ascii=False))

        def atender(self, funcion, pedido):
            try:
                self.responder(200, json.dumps(funcion(pedido), ensure_ascii=False, default=str))
            except ValueError as error:
                self.error(400, str(error))
            except (OSError, sqlite3.Error) as error:
                self.error(500, f"No se pudo completar: {error}")

        def host_propio(self):
            # Sin esto, otra web podría leer los datos con un dominio que apunte a 127.0.0.1
            puerto_real = self.server.server_address[1]
            if self.headers.get("Host") in (f"127.0.0.1:{puerto_real}", f"localhost:{puerto_real}"):
                return True
            self.error(403, "Solo se puede abrir desde esta PC.")
            return False

        def do_GET(self):
            if not self.host_propio():
                return
            if self.path == "/":
                self.responder(200, PLANTILLA_DASHBOARD.read_text(encoding="utf-8"), "text/html")
            elif self.path == "/datos":
                config = leer_config()
                datos = {**leer_datos(), **{k: config[k] for k in ("intervalo_min", "omitir_aprobados")}}
                self.responder(200, json.dumps(datos, ensure_ascii=False, default=str))
            elif funcion := rutas.get("GET " + urlsplit(self.path).path):
                self.atender(funcion, dict(parse_qsl(urlsplit(self.path).query)))
            else:
                self.error(404, "No existe.")

        def do_POST(self):
            # Se lee antes de cualquier rechazo: si queda sin leer, Windows corta la conexión sin entregar la respuesta
            try:
                largo = min(max(int(self.headers.get("Content-Length", 0)), 0), 1_000_000)
            except ValueError:
                return self.error(400, "Content-Length no válido.")
            cuerpo = self.rfile.read(largo)
            if not self.host_propio():
                return
            funcion = rutas.get("POST " + self.path)
            if not funcion and self.path not in ("/intervalo", "/omitir-aprobados"):
                return self.error(404, "No existe.")
            # Exigir JSON impide que un formulario de otra web cambie la configuración
            if self.headers.get_content_type() != "application/json":
                return self.error(415, "Se esperaba JSON.")
            if funcion:
                try:
                    pedido = json.loads(cuerpo)
                except ValueError:
                    pedido = None
                if not isinstance(pedido, dict):
                    return self.error(400, "Se esperaba un objeto JSON.")
                return self.atender(funcion, pedido)
            _, minimo, maximo = LIMITES["intervalo_min"]
            try:
                pedido = json.loads(cuerpo)
                if self.path == "/intervalo":
                    cambio = {"intervalo_min": pedido["minutos"]}
                    valido = type(pedido["minutos"]) is int and minimo <= pedido["minutos"] <= maximo
                else:
                    cambio = {"omitir_aprobados": pedido["activo"]}
                    valido = type(pedido["activo"]) is bool
                if not valido:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.error(400, f"Escribe un número entero de {minimo} a {maximo} minutos."
                                  if self.path == "/intervalo" else "Se esperaba activo: true o false.")
            try:
                guardar_config({**leer_config(), **cambio})
            except OSError as error:
                return self.error(500, f"No se pudo guardar: {error}")
            al_cambiar()
            self.responder(200, json.dumps(cambio))

        def log_message(self, *_):
            pass  # una línea por consulta llenaría la pestaña Actividad

    return ServidorWeb(("127.0.0.1", puerto), Pagina)


# ==========================================
# NOTIFICACIONES DE WINDOWS
# ==========================================

_SCRIPT_TOAST = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:MONITOR_TOAST)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""


def notificar(titulo, texto):
    """Notificación nativa de Windows sin dependencias (vía PowerShell). Falla en silencio."""
    xml = ('<toast><visual><binding template="ToastGeneric">'
           f'<text>{escape(titulo)}</text><text>{escape(texto)}</text>'
           '</binding></visual></toast>')
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             base64.b64encode(_SCRIPT_TOAST.encode("utf-16-le")).decode()],
            env={**os.environ, "MONITOR_TOAST": xml}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except OSError:
        pass


# ==========================================
# MOTOR (hilo propio con su bucle asyncio; el navegador solo se abre para iniciar sesión o ver el portal)
# ==========================================

class SesionExpirada(Exception):
    pass


class NavegadorCerrado(Exception):
    pass


class Motor:
    """Se comunica con la ventana solo por salida(tipo, valor), que debe ser seguro entre hilos."""

    def __init__(self, salida):
        self.salida = salida
        self.loop = None
        self.tarea = None
        self.despertar = None
        self.hilo = threading.Thread(target=self._correr, daemon=True, name="motor-monitor")
        self.api = None                 # peticiones HTTP con la sesión guardada
        self.context = None             # Chromium, solo mientras está abierto
        self.libre = None               # pestaña vacía con la que arranca Chromium, para el primero que la pida
        self.abriendo = asyncio.Lock()  # Chromium no abre dos veces el mismo perfil
        self.sesion_ok = False
        self.forzar = False
        self.pausado = False
        self.revisando = False
        self.fin_ultimo = None          # monotonic del fin de la última revisión
        self.ultimo_completo = None     # monotonic de la última búsqueda completa
        self.leidos = set()             # registros leídos y guardados desde que se abrió el monitor
        self.ultimo_contacto = time.monotonic()

    # ----- llamadas desde la ventana (otro hilo) -----

    def iniciar(self):
        self.hilo.start()

    def _en_bucle(self, funcion):
        if self.loop is not None and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(funcion)
            except RuntimeError:
                pass

    def revisar_ahora(self):
        def accion():
            self.forzar = True
            self.despertar.set()
        self._en_bucle(accion)

    def pausar(self, valor):
        def accion():
            self.pausado = valor
            self.despertar.set()
        self._en_bucle(accion)

    def reprogramar(self):
        """La configuración cambió: recalcula la próxima revisión."""
        self._en_bucle(lambda: self.despertar.set())

    def abrir_url(self, url):
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._abrir_url(url), self.loop)

    def abrir_portal(self):
        self.abrir_url(PLAN_URL)

    def detener(self, espera=15):
        if self.tarea is not None:
            self._en_bucle(self.tarea.cancel)
        self.hilo.join(espera)

    # ----- dentro del hilo del motor -----

    def log(self, texto):
        self.salida("log", f"[{datetime.now():%H:%M:%S}] {texto}\n")

    def _correr(self):
        try:
            asyncio.run(self._principal())
        except BaseException as error:  # noqa: BLE001 - el hilo no debe morir en silencio
            if not isinstance(error, (asyncio.CancelledError, KeyboardInterrupt)):
                self.salida("log", traceback.format_exc())
        finally:
            self.salida("sesion", "detenido")

    async def _principal(self):
        from playwright.async_api import async_playwright
        self.loop = asyncio.get_running_loop()
        self.tarea = asyncio.current_task()
        self.despertar = asyncio.Event()
        async with async_playwright() as playwright:
            self.playwright = playwright
            try:
                while True:
                    try:
                        await self._asegurar_sesion()
                        await self._esperar_turno()
                        await self._ciclo()
                    except SesionExpirada:
                        self.sesion_ok = False
                        self.log("La sesión expiró.")
                    except NavegadorCerrado:
                        self.log("No se inició sesión. Pulsa 'Revisar ahora' para volver a intentarlo.")
                        self.salida("sesion", "cerrado")
                        self.salida("proximo", None)
                        self.forzar = False
                        while not self.forzar:
                            await self._esperar(None)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:  # noqa: BLE001
                        self.sesion_ok = False  # se vuelve a comprobar por HTTP, sin abrir el navegador
                        self.log(f"Error: {error}")
                        self.salida("log", traceback.format_exc())
                        self.salida("sesion", "error")
                        self.fin_ultimo = time.monotonic() - leer_config()["intervalo_min"] * 60 + 120
                        await self._esperar(60)
            finally:
                try:
                    if self.sesion_ok:
                        self._guardar_sesion(await self.api.storage_state())  # por si el portal renovó la cookie
                    if self.context is not None:
                        await self.context.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _esperar(self, segundos):
        self.despertar.clear()
        try:
            await asyncio.wait_for(self.despertar.wait(), timeout=segundos)
        except asyncio.TimeoutError:
            pass

    # ----- sesión -----

    def _guardar_sesion(self, estado):
        servidor = urlsplit(PLAN_URL).hostname
        cookies = [c for c in estado["cookies"] if servidor.endswith(c["domain"].lstrip("."))]
        SESION.write_text(json.dumps({"cookies": cookies, "origins": []}), encoding="utf-8")

    async def _sesion_guardada(self):
        """Prepara las peticiones con la sesión guardada. False si no hay o el portal ya no la acepta."""
        try:
            estado = json.loads(SESION.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if self.api is not None:
            await self.api.dispose()
        self.api = await self.playwright.request.new_context(
            storage_state=estado, user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
        try:
            await descargar(self.api, PLAN_URL)
        except RuntimeError as error:
            if "expir" in str(error).lower():
                return False
            raise
        return True

    async def _asegurar_sesion(self):
        if self.sesion_ok:
            return
        self.salida("sesion", "verificando")
        if not await self._sesion_guardada():
            await self._iniciar_sesion()
            if not await self._sesion_guardada():
                self.log("El portal no aceptó la sesión fuera del navegador.")
                raise NavegadorCerrado
        self.sesion_ok = True
        self.ultimo_contacto = time.monotonic()
        self.salida("sesion", "ok")
        self.log("Sesión lista.")

    async def _iniciar_sesion(self):
        """Abre Chromium hasta que el usuario entre al portal, guarda la sesión y lo cierra."""
        contexto = await self._abrir_navegador()
        pagina = await self._pestana(contexto)
        avisado = False
        while True:
            if self.context is not contexto or pagina.is_closed():
                raise NavegadorCerrado
            try:
                if "/login" not in pagina.url.lower():
                    if urlsplit(PLAN_URL).path.lower() not in pagina.url.lower():
                        await pagina.goto(PLAN_URL, wait_until="domcontentloaded", timeout=60000)
                    await pagina.locator("form#w0 input#name").wait_for(state="visible", timeout=5000)
                    break
            except Exception:  # noqa: BLE001 - aún en el login, el portal no responde o se cerró la ventana
                pass
            if not avisado and self.context is contexto and not pagina.is_closed():
                avisado = True
                self.salida("sesion", "login")
                self.salida("proximo", None)
                self.log("Inicia sesión y resuelve el CAPTCHA en el navegador del monitor.")
                if leer_config()["notificar_windows"]:
                    notificar("Monitor de registros", "Inicia sesión en el portal para seguir revisando.")
                await self._al_frente(pagina)
            await asyncio.sleep(1)
        self._guardar_sesion(await contexto.storage_state())
        # Si además hay registros abiertos, no se le cierran al usuario
        await (contexto if all(p is pagina for p in contexto.pages) else pagina).close()

    # ----- navegador -----

    async def _abrir_navegador(self):
        async with self.abriendo:
            if self.context is not None:
                return self.context
            try:
                contexto = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir=str(PERFIL), headless=False, viewport={"width": 1400, "height": 850})
            except Exception as error:  # noqa: BLE001
                self.log(f"No se pudo abrir el navegador ({error}). ¿Hay otro monitor abierto?")
                raise NavegadorCerrado from None

            def al_cerrar(*_):
                if self.context is contexto:
                    self.context = None
            contexto.on("close", al_cerrar)
            self.context, self.libre = contexto, contexto.pages[0] if contexto.pages else None
            return contexto

    async def _pestana(self, contexto):
        pagina, self.libre = self.libre, None
        return pagina if pagina and not pagina.is_closed() else await contexto.new_page()

    async def _al_frente(self, pagina):
        try:
            cdp = await pagina.context.new_cdp_session(pagina)
            ventana = (await cdp.send("Browser.getWindowForTarget"))["windowId"]
            await cdp.send("Browser.setWindowBounds", {"windowId": ventana, "bounds": {"windowState": "normal"}})
            await cdp.detach()
            await pagina.bring_to_front()
        except Exception:  # noqa: BLE001
            pass

    async def _abrir_url(self, url):
        try:
            if not self.sesion_ok:
                self.log("Primero inicia sesión en el portal.")
                if self.context is not None and self.context.pages:
                    await self._al_frente(self.context.pages[-1])
                else:
                    self.forzar = True
                    self.despertar.set()
                return
            contexto = await self._abrir_navegador()
            await contexto.add_cookies((await self.api.storage_state())["cookies"])
            pagina = await self._pestana(contexto)
            await pagina.goto(url, wait_until="domcontentloaded", timeout=60000)
            await self._al_frente(pagina)
        except NavegadorCerrado:
            pass  # el motivo ya quedó en Actividad
        except Exception as error:  # noqa: BLE001
            self.log(f"No se pudo abrir {url}: {error}")

    def _proximo(self, config):
        if self.fin_ultimo is None:
            return time.monotonic()
        return self.fin_ultimo + config["intervalo_min"] * 60

    async def _esperar_turno(self):
        while True:
            config = leer_config()
            if self.forzar:
                self.forzar = False
                return
            proximo = self._proximo(config)
            ahora = time.monotonic()
            if not self.pausado and ahora >= proximo:
                return
            self.salida("pausado", self.pausado)
            self.salida("proximo", None if self.pausado else datetime.now() + timedelta(seconds=proximo - ahora))
            mantener = self.ultimo_contacto + MANTENER_SESION_S
            limite = mantener if self.pausado else min(proximo, mantener)
            await self._esperar(max(1.0, limite - ahora))
            if time.monotonic() >= mantener:
                await self._mantener_sesion()

    async def _mantener_sesion(self):
        try:
            await descargar(self.api, PLAN_URL)
        except RuntimeError as error:
            if "expir" in str(error).lower():
                raise SesionExpirada from None
            self.log(f"Aviso al mantener la sesión: {error}")
        self.ultimo_contacto = time.monotonic()

    async def _ciclo(self):
        config = leer_config()
        lista = leer_lista()
        if not lista:
            self.log("La lista de seguimiento está vacía.")
            self.fin_ultimo = time.monotonic()
            self.salida("ciclo_fin", {"eventos": [], "duracion": 0, "errores": 0, "completo": False, "total": 0})
            return
        completo = (self.ultimo_completo is None
                    or time.monotonic() - self.ultimo_completo >= config["refresco_completo_min"] * 60)
        inicio = time.monotonic()
        self.revisando = True
        self.salida("proximo", None)
        self.salida("ciclo_inicio", {"total": len(lista), "completo": completo})
        self.log(f"Revisando {len(lista)} statements ({'búsqueda completa' if completo else 'reusando IDs'}).")
        try:
            sesion = self.api
            try:
                formulario = await descargar(sesion, PLAN_URL)
            except RuntimeError as error:
                if "expir" in str(error).lower():
                    raise SesionExpirada from None
                raise
            con = conectar()
            try:
                conocidos = items_por_clave(con)
                ultimas = ultimas_fotos(con)
                turnos = asyncio.Semaphore(max(1, int(config["paralelo"])))
                hechos = 0

                async def revisar(nombre):
                    nonlocal hechos
                    res = await self._revisar_statement(nombre, sesion, formulario, conocidos, ultimas,
                                                        turnos, completo, config)
                    hechos += 1
                    self.salida("progreso", (hechos, len(lista)))
                    return res

                resultados = await asyncio.gather(*(revisar(nombre) for nombre in lista))
                errores = [r["error"] for r in resultados if r["error"]]
                errores += [reg["error"] for r in resultados for reg in r["registros"] if reg.get("error")]
                expirada = any("expir" in error.lower() for error in errores)
                ts = ahora_txt()
                eventos = procesar(con, ts, resultados, int(config["dias_estancado"]))
                registros = [reg for r in resultados for reg in r["registros"]]
                self.leidos.update(reg["item"] for reg in registros if reg["metricas"])
                omitidos = sum(reg.get("omitido", False) for reg in registros)
            finally:
                con.close()
            for error in errores[:20]:
                self.log(f"  Error: {error}")
            if len(errores) > 20:
                self.log(f"  … y {len(errores) - 20} errores más.")
            if expirada:
                raise SesionExpirada
            self.ultimo_contacto = time.monotonic()
            if completo and not errores:
                self.ultimo_completo = time.monotonic()
            duracion = time.monotonic() - inicio
            self.log(f"Revisión terminada en {duracion / 60:.1f} min: {len(eventos)} novedad(es), "
                     f"{len(errores)} error(es)" + (f", {omitidos} aprobado(s) omitido(s)." if omitidos else "."))
            self.salida("ciclo_fin", {"eventos": eventos, "duracion": duracion, "errores": len(errores),
                                      "completo": completo, "total": len(lista)})
            self._avisar(eventos, config)
        finally:
            self.revisando = False
            self.fin_ultimo = time.monotonic()

    async def _revisar_statement(self, nombre, sesion, formulario, conocidos, ultimas, turnos, completo, config):
        clave = nombre.casefold()
        res = {"clave": clave, "nombre": nombre, "estado": "OK", "error": None, "registros": [], "completo": False}
        try:
            registros = None if completo else conocidos.get(clave)
            if not registros:
                async with turnos:
                    registros = await obtener_todos_registros(sesion, url_busqueda(formulario, nombre))
                if not registros:
                    res.update(estado="NO CREADO", completo=True)
                    return res
                registros = descartar_por_categoria(registros, config["omitir"])
                res["completo"] = True
        except Exception as error:  # noqa: BLE001
            res.update(estado="ERROR", error=f"{nombre}: {error}")
            return res

        async def detallar(reg):
            # Se mira también el status guardado: el recién aprobado se lee una vez más para guardar cómo quedó
            if (config["omitir_aprobados"] and reg["item"] in self.leidos
                    and ultimas[reg["item"]]["process_status"] == reg.get("Process status") == APROBADO):
                return {**reg, "metricas": None, "omitido": True}
            if not completo and terminado(ultimas.get(reg["item"])):
                return {**reg, "metricas": None}  # ya está 100% aprobado: no se vuelve a leer
            try:
                async with turnos:
                    detalles = await leer_resumen_imagenes(sesion, reg["item"])
                return {**reg, "metricas": resumir(detalles, reg.get("Process status")),
                        "tareas": resumir_tareas(detalles)}
            except Exception as error:  # noqa: BLE001
                return {**reg, "metricas": None, "error": f"{nombre} ID {reg['item']}: {error}"}

        res["registros"] = await asyncio.gather(*(detallar(reg) for reg in registros if reg.get("item")))
        return res

    def _avisar(self, eventos, config):
        activos = [e for e in eventos if config["avisos"].get(e[3], True)]
        if not activos:
            return
        self.salida("avisar", activos)
        if not config["notificar_windows"]:
            return
        conteo = Counter(TIPOS_EVENTO.get(e[3], e[3]) for e in activos)
        resumen = " · ".join(f"{n} {tipo.lower()}" for tipo, n in conteo.most_common())
        statements = len({e[1] for e in activos})
        notificar(f"Monitor de registros: {len(activos)} novedad(es) en {statements} statement(s)", resumen)


# ======================================================================
# Ventana para tener abierta durante la jornada.
# La ventana muestra monitor_dashboard.html; esta clase guarda el estado y atiende sus botones.
# ======================================================================

ESTADOS_SESION = {
    "iniciando": "Iniciando…",
    "verificando": "Verificando sesión…",
    "login": "Inicia sesión en el navegador",
    "ok": "Sesión activa",
    "error": "Error, reintentando",
    "cerrado": "Sin sesión: pulsa Revisar ahora",
    "detenido": "Motor detenido",
    "sin_portal": "Sin portal (modo prueba)",
}
RECARGA_S = 5 * 60


class Escritor:
    """Reemplaza stdout/stderr (con pythonw no existen): todo va a la pestaña Actividad y a un log."""

    def __init__(self, cola):
        self.cola = cola
        self.candado = threading.Lock()

    def write(self, texto):
        if not texto:
            return
        self.cola.put(("log", texto))
        with self.candado:
            try:
                with LOG.open("a", encoding="utf-8") as archivo:
                    archivo.write(texto)
            except OSError:
                pass

    def flush(self):
        pass


def activo(pedido):
    if type(pedido.get("activo")) is not bool:
        raise ValueError("Se esperaba activo: true o false.")
    return pedido["activo"]


def validar_config(pedido):
    """Los ajustes de la ventana Configuración, o ValueError con el motivo."""
    config = {}
    for clave, (nombre, minimo, maximo) in LIMITES.items():
        config[clave] = pedido.get(clave)
        if type(config[clave]) is not int or not minimo <= config[clave] <= maximo:
            raise ValueError(f"{nombre}: escribe un número entero de {minimo} a {maximo}.")
    omitir, avisos, windows = (pedido.get(k) for k in ("omitir", "avisos", "notificar_windows"))
    if not isinstance(omitir, list) or not all(isinstance(p, str) for p in omitir):
        raise ValueError("Las categorías que se omiten deben ser una lista de textos.")
    if (not isinstance(avisos, dict) or set(avisos) != set(TIPOS_EVENTO)
            or not all(type(v) is bool for v in (*avisos.values(), windows))):
        raise ValueError("Los avisos deben ser true o false.")
    return {**config, "omitir": [p.strip() for p in omitir if p.strip()], "avisos": avisos,
            "notificar_windows": windows}


class Monitor:
    """El motor y los botones solo dejan mensajes en la cola; atender() los procesa en un único hilo."""

    def __init__(self):
        self.cola = queue.Queue()
        sys.stdout = sys.stderr = Escritor(self.cola)
        self.motor = Motor(lambda tipo, valor: self.cola.put((tipo, valor)))
        self.ventana = None
        self.fin = False
        self.sesion = "iniciando"
        self.pausado = False
        self.encima = False
        self.proximo = None
        self.progreso = None  # solo durante una revisión
        self.ultima_revision = None
        self.actividad = deque(maxlen=3000)  # (número, texto)
        self.escritos = 0
        self.version = ""
        self.publicado = {"filas": [], "eventos": [], "tipos": TIPOS_EVENTO, "dias_estancado": 0,
                          "generado": ahora_txt()}  # se reemplaza entero, nunca se modifica
        self.recargar()

    # ----- lo que pide la página (hilos del servidor) -----

    def rutas(self):
        return {
            "GET /estado": self.estado,
            "GET /opciones": lambda _: {"lista": leer_lista(), "config": leer_config(), "tipos": TIPOS_EVENTO,
                                        "limites": LIMITES},
            "GET /ultima-consulta": self.ultima_consulta,
            "POST /revisar": lambda _: self.motor.revisar_ahora(),
            "POST /pausar": self.pausar,
            "POST /abrir-portal": lambda _: self.motor.abrir_portal(),
            "POST /abrir": self.abrir,
            "POST /encima": self.siempre_visible,
            "POST /vistas": self.marcar_vistas,
            "POST /lista": self.cambiar_lista,
            "POST /config": self.cambiar_config,
        }

    def estado(self, consulta):
        desde = int(consulta.get("desde", 0))
        momento, resumen = self.ultima_revision or (None, None)
        return {
            "version": self.version, "sesion": {"clave": self.sesion, "texto": ESTADOS_SESION.get(self.sesion, self.sesion)},
            "pausado": self.pausado, "encima": self.encima, "progreso": self.progreso,
            "proxima": self.proximo and f"{self.proximo:%Y-%m-%d %H:%M:%S}",
            "ultima_revision": momento and {
                "ts": f"{momento:%Y-%m-%d %H:%M:%S}", "minutos": round(resumen["duracion"] / 60, 1),
                "novedades": len(resumen["eventos"]), "errores": resumen["errores"]},
            "actividad": [texto for n, texto in list(self.actividad) if n > desde], "escritos": self.escritos,
        }

    def ultima_consulta(self, _):
        candidatos = sorted(CONSULTAS.glob("*/statements.txt"), key=lambda r: r.stat().st_mtime)
        if not candidatos:
            raise ValueError(f"No hay consultas en {CONSULTAS}.")
        return {"nombre": candidatos[-1].parent.name,
                "lista": valores_unicos(candidatos[-1].read_text(encoding="utf-8-sig"))}

    def pausar(self, pedido):
        valor = activo(pedido)
        self.motor.pausar(valor)
        self.cola.put(("pausado", valor))

    def abrir(self, pedido):
        item = pedido.get("item")
        if not isinstance(item, str) or not re.fullmatch(r"[0-9]+", item):
            raise ValueError("ID no válido.")
        self.motor.abrir_url(url_detalle(item))

    def siempre_visible(self, pedido):
        self.encima = activo(pedido)
        if self.ventana is not None:
            self.ventana.on_top = self.encima

    def marcar_vistas(self, pedido):
        """Con id, solo esa novedad; sin id, todas."""
        numero = pedido.get("id")
        if numero is not None and type(numero) is not int:
            raise ValueError("Novedad no válida.")
        con = conectar()
        try:
            con.execute("UPDATE eventos SET visto = 1 WHERE visto = 0 AND id = COALESCE(?, id)", (numero,))
            con.commit()
        finally:
            con.close()
        self.cola.put(("recargar", None))

    def cambiar_lista(self, pedido):
        if not isinstance(pedido.get("texto"), str):
            raise ValueError("Se esperaba el texto de la lista.")
        antes, nuevos = set(leer_lista()), valores_unicos(pedido["texto"])
        guardar_lista(nuevos)
        self.cola.put(("recargar", None))
        if set(nuevos) - antes:
            self.motor.revisar_ahora()

    def cambiar_config(self, pedido):
        guardar_config({**leer_config(), **validar_config(pedido)})
        self.cola.put(("config", None))

    # ----- hilo propio: mensajes del motor y de los botones -----

    def atender(self):
        self.titular()  # aquí la ventana ya existe; antes, pywebview esperaría 20 s y fallaría
        if os.environ.get("MONITOR_SIN_PORTAL") == "1":
            self.sesion = "sin_portal"
        else:
            self.motor.iniciar()
        recarga = time.monotonic() + RECARGA_S
        while not self.fin:
            try:
                recargar = False
                try:
                    recargar = self.recibir(*self.cola.get(timeout=1))
                except queue.Empty:
                    pass
                # Aunque no haya revisiones, refresca 'Sin avance' y 'Hoy' (p. ej. al pasar la medianoche)
                if recargar or (time.monotonic() >= recarga and self.progreso is None):
                    recarga = time.monotonic() + RECARGA_S
                    self.recargar()
            except Exception:  # noqa: BLE001 - el hilo no debe morir en silencio
                self.escribir(traceback.format_exc())

    def recibir(self, tipo, valor):
        """Devuelve True si hay que volver a leer el historial."""
        if tipo == "log":
            self.escribir(valor)
        elif tipo == "sesion":
            self.sesion, self.progreso = valor, None  # si la sesión caduca a mitad de una revisión, no hay ciclo_fin
            if valor == "login":
                self.alertar()
        elif tipo == "proximo":
            self.proximo = valor
        elif tipo == "pausado":
            self.pausado = valor
        elif tipo == "ciclo_inicio":
            self.progreso = {"hechos": 0, **valor}
        elif tipo == "progreso":
            self.progreso = {**(self.progreso or {}), "hechos": valor[0], "total": valor[1]}
        elif tipo == "ciclo_fin":
            self.ultima_revision, self.progreso = (datetime.now(), valor), None
        elif tipo == "config":
            self.motor.reprogramar()
        elif tipo == "avisar":
            self.alertar()
        return tipo in ("ciclo_fin", "config", "recargar")

    def recargar(self):
        config = leer_config()
        try:
            con = conectar()
            try:
                filas = cargar_vista(con, leer_lista(), int(config["dias_estancado"]))
                eventos = cargar_eventos(con)
            finally:
                con.close()
        except Exception as error:  # noqa: BLE001
            self.escribir(f"No se pudo leer el historial: {error}\n")
            return
        self.publicado = {"filas": filas, "eventos": eventos, "tipos": TIPOS_EVENTO,
                          "dias_estancado": config["dias_estancado"], "generado": ahora_txt()}
        self.version = str(time.time_ns())  # texto: no cabe exacto en un número de JavaScript
        self.titular()

    def titular(self):
        if self.ventana is not None:
            pendientes = sum(not e["visto"] for e in self.publicado["eventos"])
            self.ventana.set_title(f"({pendientes}) Monitor de registros" if pendientes else "Monitor de registros")

    def escribir(self, texto):
        self.escritos += 1
        self.actividad.append((self.escritos, texto))

    def alertar(self):
        """Hace parpadear la ventana en la barra de tareas hasta que se le preste atención."""
        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("dwFlags", ctypes.c_uint),
                        ("uCount", ctypes.c_uint), ("dwTimeout", ctypes.c_uint)]
        try:
            hwnd = self.ventana.native.Handle.ToInt64()
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x3 | 0xC, 0, 0)
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:  # noqa: BLE001 - la ventana puede estar cerrándose
            pass


def abrir_ventana():
    import webview  # aquí para que las pruebas no lo necesiten
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Monitor.Registros")
    CARPETA.mkdir(exist_ok=True)
    monitor = Monitor()

    def servir(puerto):
        return crear_servidor(lambda: monitor.publicado, lambda: monitor.cola.put(("config", None)), puerto,
                              monitor.rutas())
    try:
        servidor = servir(PUERTO)
    except OSError:
        servidor = servir(0)
        monitor.escribir(f"El puerto {PUERTO} está ocupado (¿hay otro monitor abierto?): "
                         "esta vez no se recuerdan los filtros.\n")
    threading.Thread(target=servidor.serve_forever, daemon=True, name="servidor-web").start()

    pantalla = webview.screens[0]
    monitor.ventana = webview.create_window(
        "Monitor de registros", f"http://127.0.0.1:{servidor.server_address[1]}/",
        width=min(1380, int(pantalla.width * 0.95)), height=min(860, int(pantalla.height * 0.88)),
        min_size=(900, 560), text_select=True, zoomable=True, confirm_close=True,
        localization={"global.quitConfirmation": "¿Cerrar el monitor? Dejará de revisar los statements."})
    try:
        webview.start(monitor.atender, gui="edgechromium", private_mode=False, storage_path=str(CARPETA / "ventana"))
    finally:
        monitor.fin = True
        servidor.shutdown()
        servidor.server_close()  # libera el puerto antes de esperar al navegador
        if monitor.motor.hilo.is_alive():
            monitor.motor.detener()


def main():
    try:
        abrir_ventana()
    except Exception as error:  # noqa: BLE001 - con pythonw no se vería nada
        CARPETA.mkdir(exist_ok=True)
        with LOG.open("a", encoding="utf-8") as archivo:
            archivo.write(traceback.format_exc())
        ayuda = "\n\nInstálalo con: python -m pip install -r requirements.txt" if isinstance(error, ImportError) else ""
        ctypes.windll.user32.MessageBoxW(None, f"No se pudo abrir el monitor: {error}{ayuda}", "Monitor de registros", 0x10)


if __name__ == "__main__":
    main()
