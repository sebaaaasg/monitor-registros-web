# Monitor de registros en un portal web

Vigila una lista de registros en un portal web que no ofrece una API y avisa cuando algo cambia.

> Versión pública. La dirección del portal no está incluida y los sitios, proveedores y registros son **ficticios**.

![Monitor con datos ficticios](docs/monitor.png)

## El problema

Para saber si llegaron fotos nuevas, si rechazaron alguna o si un proveedor dejó de avanzar, había que abrir los registros del portal uno por uno, varias veces al día.

## La solución

1. **Escribes la lista** de registros que quieres vigilar.
2. **Tú inicias sesión** y resuelves el CAPTCHA en el navegador que se abre. El programa no pide tu contraseña; la sesión queda en tu PC.
3. **Revisa el portal** cada cierto tiempo por HTTP, sin dejar el navegador abierto.
4. **Compara con la revisión anterior** y guarda el historial en SQLite.
5. **Avisa** con una notificación de Windows: rechazos, fotos nuevas, aprobaciones, cambios de estado y registros sin avance.

## Cuidados

- Solo lee el portal; no modifica ningún registro.
- Limita las peticiones simultáneas y no vuelve a leer en cada revisión lo que ya está aprobado.
- Si la sesión caduca, avisa y espera a que entres. Si el portal no responde, lo reintenta solo.
- La página de la ventana solo se sirve en `127.0.0.1` y rechaza los pedidos de otras webs.

## Cómo probarlo

Requiere Windows 10 u 11 y Python 3.10 o superior (probado con 3.15).

```
pip install -r requirements.txt
python -m playwright install chromium
```

**Sin portal:** `python demo.py` abre el monitor con datos ficticios.

**Pruebas**, con un portal simulado:

```
python test_servidor_monitor.py
python test_sesion_monitor.py
python test_tareas_monitor.py
python test_omitir_aprobados.py
```

**Con tu portal:** copia `config.ejemplo.json` como `config.json`, edítalo y abre `Abrir_Monitor.bat`:

| Clave | Qué es |
|---|---|
| `portal` | Dirección base de los registros, sin `/index` |
| `detalle` | Última parte de la dirección de la página de imágenes |

El código espera un portal con los mismos campos y tablas; con otro distinto hay que adaptar `portal.py`.

## Archivos

| Archivo | Función |
|---|---|
| `monitor.py` | Motor, historial, avisos y ventana |
| `portal.py` | Lectura del portal |
| `monitor_dashboard.html` | Pantalla de la ventana |
| `demo.py` | Abre el monitor con datos ficticios |
| `test_*.py` | Pruebas |

El botón «Usar la última consulta» toma la lista del proyecto `gestor-registros-web`, si está en la carpeta de al lado. Es opcional.

## Privacidad

`.gitignore` deja fuera `config.json`, el perfil del navegador y la carpeta `monitor/`, que guarda la sesión, la lista y el historial. No los subas a mano.

## Limitaciones

- Solo funciona en Windows.
- Solo revisa mientras la ventana está abierta.
- Si el portal cambia su HTML, hay que ajustar los selectores.
- Úsalo solo en portales donde tengas permiso.

## Tecnologías

Python, Playwright, Scrapling, SQLite, pywebview, HTML y JavaScript. Desarrollado con ayuda de Claude.
