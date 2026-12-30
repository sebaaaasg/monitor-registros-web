"""Lectura del portal por HTTP. La dirección del portal se lee de config.json."""
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

try:
    import playwright  # noqa: F401 - lo usa monitor.py; aquí solo se comprueba que esté
    from scrapling import Selector
except ImportError as error:
    if Path(sys.executable).name.lower() == "pythonw.exe":  # las ventanas no tienen consola: no se vería nada
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"Falta instalar una librería: {error}\n\nInstálala con: "
                                         "python -m pip install -r requirements.txt", "Monitor de registros", 0x10)
    raise


def leer_direccion():
    """config.json no se sube al repositorio; sin él vale config.ejemplo.json, que apunta a esta misma PC."""
    carpeta = Path(__file__).resolve().parent
    ruta = carpeta / "config.json"
    if not ruta.exists():
        ruta = carpeta / "config.ejemplo.json"
    return json.loads(ruta.read_text(encoding="utf-8-sig"))


DIRECCION = leer_direccion()
PORTAL = DIRECCION["portal"].rstrip("/")
PLAN_URL = PORTAL + "/index"
TABLA = "table.table-striped.table-bordered"
COLUMNAS_PORTAL = ("Statement number", "Partner", "BTS", "Item Category", "Description", "Start at", "Process status")
RUTA_DETALLE = f"{urlparse(PORTAL).path}/{DIRECCION['detalle']}"
# Tipo de búsqueda -> (parámetro del formulario del portal, columna donde va el valor buscado, etiqueta)
TIPOS_BUSQUEDA = {
    "statement": ("name", "Statement number", "Statement"),
    "bts": ("bts_code", "BTS", "BTS"),
}
PARAMETROS_FILTRO = ("name", "partner_id", "bts_code", "item_category_id", "is_exported",
                     "status", "start_at", "process_status", "last_update")
CONTEOS_IMAGEN = {
    "imgstatus0": "Imagenes pendientes",
    "imgstatus1": "Imagenes aprobadas",
    "imgstatus2": "Imagenes rechazadas",
}
CONTEOS_ITEM = {
    "itemstatus-0": "Items sin imagenes (estado 0)",
    "itemstatus-1": "Items pendientes (estado 1)",
    "itemstatus-2": "Items con rechazo (estado 2)",
    "itemstatus-3": "Items aprobados (estado 3)",
}


def valores_unicos(texto):
    """Valores no vacios, sin duplicados y en el orden original."""
    return list(dict.fromkeys(linea.strip() for linea in texto.splitlines() if linea.strip()))


def descartar_por_categoria(registros, palabras):
    """Quita los registros cuyo Item Category contenga alguna de las palabras (sin distinguir mayusculas)."""
    palabras = [palabra.casefold() for palabra in palabras if palabra.strip()]
    return [registro for registro in registros
            if not any(palabra in registro.get("Item Category", "").casefold() for palabra in palabras)]


async def descargar(sesion, url):
    """GET con las cookies del navegador (sin renderizar la página); devuelve el HTML ya parseado."""
    respuesta = await sesion.get(url, timeout=60000)
    try:
        if "/login" in respuesta.url.lower():
            raise RuntimeError("La sesión expiró.")
        if not respuesta.ok:
            raise RuntimeError(f"El portal respondió HTTP {respuesta.status}.")
        return Selector(await respuesta.body(), url=respuesta.url)
    finally:
        await respuesta.dispose()


def _valor_de_lista(opciones, buscado):
    """Si el filtro es una lista desplegable, devuelve el value de la opción que corresponde al texto buscado."""
    objetivo = buscado.casefold()
    exactas = [v for v, t in opciones if v and objetivo in (v.casefold(), t.casefold())]
    if not exactas:
        # Opciones del tipo "SITIO001 - Nombre del sitio"
        exactas = [v for v, t in opciones
                   if v and re.match(re.escape(objetivo) + r"(?![0-9a-z])", t.casefold())]
    if len(exactas) > 1:
        raise RuntimeError(f"'{buscado}' coincide con varias opciones del portal.")
    # Si la lista se carga por AJAX (sin opciones), se envía el texto tal cual.
    return exactas[0] if exactas else buscado


def url_busqueda(formulario, valor, tipo="statement"):
    """Arma la URL que produce el formulario de búsqueda (es un GET), sin tener que llenarlo en el navegador."""
    parametro = TIPOS_BUSQUEDA[tipo][0]
    campo = formulario.css(f'form#w0 [name="{parametro}"]').first
    if campo is None:
        raise RuntimeError(f"El formulario no tiene el campo '{parametro}'.")
    filtro = valor
    if campo.tag.lower() == "select":
        opciones = [(o.attrib.get("value", ""), o.get_all_text(separator="").strip()) for o in campo.css("option")]
        filtro = _valor_de_lista(opciones, valor)
    consulta = dict.fromkeys(PARAMETROS_FILTRO, "")
    consulta[parametro] = filtro
    return f"{PLAN_URL}?{urlencode(consulta)}"


def extraer_registros(documento):
    tabla = documento.css(TABLA).first
    if tabla is None:
        raise RuntimeError("No se encontró la tabla de registros.")
    posiciones = {
        " ".join(titulo.get_all_text(separator=" ").split()).casefold(): i
        for i, titulo in enumerate(tabla.css("thead tr th"))
    }
    faltantes = [columna for columna in COLUMNAS_PORTAL if columna.casefold() not in posiciones]
    if faltantes:
        raise RuntimeError("Columnas no encontradas: " + ", ".join(faltantes))
    indices = [posiciones[columna.casefold()] for columna in COLUMNAS_PORTAL]
    ultimo_indice = max(indices)
    registros = []
    for fila in tabla.css("tbody tr"):
        celdas = fila.xpath("./td | ./th")
        if len(celdas) <= ultimo_indice:
            continue
        registro = {
            columna: celdas[indice].get_all_text(separator="").strip()
            for columna, indice in zip(COLUMNAS_PORTAL, indices)
        }
        anio = re.search(r"(?<!\d)[12]\d{3}(?!\d)", registro["Start at"])
        registro["Start at"] = anio.group() if anio else ""
        link = fila.css(f'a[href*="{RUTA_DETALLE}?"]').first
        if link is not None:
            enlace = urlparse(urljoin(documento.url, link.attrib["href"]))
            item = parse_qs(enlace.query).get("id", [""])[0]
            if enlace.path == RUTA_DETALLE and re.fullmatch(r"[0-9]+", item):
                registro["item"] = item
        registros.append(registro)
    return registros


async def obtener_todos_registros(sesion, url):
    """Lee la tabla de resultados y sigue la paginación, todo por HTTP."""
    registros = []
    visitadas = set()
    while url not in visitadas:
        visitadas.add(url)
        documento = await descargar(sesion, url)
        registros.extend(extraer_registros(documento))
        siguiente = documento.css("ul.pagination li.next:not(.disabled) a").first
        href = siguiente.attrib.get("href") if siguiente is not None else None
        if not href:
            return registros
        url = urljoin(documento.url, href)
    raise RuntimeError("La paginación volvió a una página ya consultada.")


async def leer_resumen_imagenes(sesion, item):
    documento = await descargar(sesion, urljoin(PLAN_URL, RUTA_DETALLE) + f"?id={item}")

    paneles = documento.css("#accordion .panel.item")
    if not paneles:
        raise RuntimeError("No se encontraron los ítems en el HTML de detalle.")

    detalles = []
    for panel in paneles:
        contador = panel.css(".upload-act").first
        texto = contador.get_all_text(separator=" ", strip=True) if contador is not None else ""
        total = re.search(r"Total\s+images\s*:\s*(\d+)\s*/\s*(\d+)", texto, re.I)
        if not total:
            raise RuntimeError(f"Total images no reconocido: {texto}")
        cargadas, esperadas = map(int, total.groups())
        titulo = panel.css(".panel-title a, .panel-title button").first
        if titulo is None:
            titulo = panel.css(".panel-title").first
        nombre = " ".join(titulo.get_all_text(separator=" ").split()) if titulo is not None else ""
        clases = re.findall(r"(?<!\S)itemstatus-\d+(?!\S)", panel.attrib.get("class", ""))
        estado = clases[0] if len(clases) == 1 else None
        estados_fotos = Counter(
            next((clase for clase in foto.attrib.get("class", "").split()
                  if re.fullmatch(r"imgstatus-?\d+", clase)), None)
            for foto in panel.css(".image-a")
        )
        if sum(estados_fotos.values()) != cargadas:
            print(f"Aviso ID {item}: los estados de revisión solo incluyen las fotos presentes en el HTML.")
        detalles.append({
            "Nombre del item": nombre,
            "Imagenes cargadas": cargadas,
            "Imagenes esperadas": esperadas,
            "Imagenes faltantes": max(esperadas - cargadas, 0),
            "Cumplimiento (%)": round(cargadas / esperadas * 100, 2) if esperadas else 0,
            **{columna: int(estado == clave) for clave, columna in CONTEOS_ITEM.items()},
            "Items estado desconocido": int(estado not in CONTEOS_ITEM),
            **{columna: estados_fotos[estado] for estado, columna in CONTEOS_IMAGEN.items()},
            "Imagenes estado desconocido": sum(n for estado, n in estados_fotos.items() if estado not in CONTEOS_IMAGEN),
        })
    return detalles
