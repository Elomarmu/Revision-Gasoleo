"""Descarga la última Excel semanal de precios del gasóleo del Ministerio de
Transportes y actualiza data.json para la calculadora.

Además consulta la calculadora oficial del Ministerio (apps.fomento.gob.es), que
publica el Pmed antes que la Excel e incluye los días de cambio de impuestos
(p. ej. 29/03, 07/07 y 07/08/2026). Desde 2026 el Pmed (≥ 7,5 t y < 7,5 t) y las
fechas salen de ella; el resto de columnas (PVP, IEH, PAI, devolución) de la Excel.

Se ejecuta desde GitHub Actions (.github/workflows/actualizar.yml).
Sale con código 0 si todo va bien, haya o no cambios.
"""
import datetime as dt
import io
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

import openpyxl

PAGINA = ("https://www.transportes.gob.es/transporte-terrestre/servicios-al-transportista/"
          "indice-de-variacion-semanal-de-los-precios-medios-del-gasoleo-en-espana")
BASE = "https://www.transportes.gob.es"
DESDE_SERIAL = 43101  # 01/01/2018
EPOCH = dt.datetime(1899, 12, 30)
DATA = Path(__file__).resolve().parent.parent / "data.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (calculadora-revision-gasoleo; +https://github.com)",
    "Accept-Language": "es-ES,es;q=0.9",
}


def descargar(url, intentos=3):
    for i in range(intentos):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if i == intentos - 1:
                raise
            print(f"Reintento {i + 1} tras error: {e}")
            time.sleep(10 * (i + 1))


def a_serial(v):
    """Fecha de Excel (número o datetime) a serial entero."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        return (v - EPOCH).days
    if isinstance(v, dt.date):
        return (dt.datetime(v.year, v.month, v.day) - EPOCH).days
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def num(v):
    if v is None or v == "":
        return None
    try:
        # Precisión completa de la Excel (7 decimales solo para quitar el ruido de coma flotante)
        return round(float(str(v).replace(",", ".")), 7)
    except ValueError:
        return None


def leer_excel(contenido):
    wb = openpyxl.load_workbook(io.BytesIO(contenido), data_only=True, read_only=True)
    if "PRECIOS_DEL_GASOLEO" not in wb.sheetnames:
        raise RuntimeError(f"No está la hoja PRECIOS_DEL_GASOLEO. Hojas: {wb.sheetnames}")

    pmed = {}
    if "PRECIOS DE REFERENCIA" in wb.sheetnames:
        # Columnas B (fecha), C (Pmed MMA >= 7,5 t), D (Pmed MMA < 7,5 t)
        for fila in wb["PRECIOS DE REFERENCIA"].iter_rows(min_col=2, max_col=4, values_only=True):
            s = a_serial(fila[0])
            if s and s > 40000 and num(fila[1]) is not None:
                pmed[s] = [num(fila[1]), num(fila[2])]

    filas = []
    # Columnas D (fecha), E (PVP), F, G, H (PVP sin IVA), I (IEH), J (PAI), K (devolución GP)
    for fila in wb["PRECIOS_DEL_GASOLEO"].iter_rows(min_col=4, max_col=11, values_only=True):
        s = a_serial(fila[0])
        if not s or s < DESDE_SERIAL or num(fila[1]) is None:
            continue
        p = pmed.get(s, [0, 0])
        filas.append([s, num(fila[1]), num(fila[4]), num(fila[5]), num(fila[6]), num(fila[7]), p[0], p[1]])

    filas.sort(key=lambda r: r[0])
    if len(filas) < 50:
        raise RuntimeError(f"Formato no reconocido: solo {len(filas)} semanas")
    return filas


def buscar_enlace(html):
    """Enlace a la Excel de precios del gasóleo. El Ministerio cambia a veces el nombre
    (p. ej. preciogasoleosemanalweb-28102026.xlsx o preciogasoleosemanalweb11-11-26.xlsx)."""
    hrefs = re.findall(r'href="([^"]+\.xlsx?)"', html, re.I)
    for h in hrefs:
        if re.search(r"precio.?gasoleo", h, re.I):
            return h
    for h in hrefs:
        if re.search(r"gasoleo|gasóleo", h, re.I):
            return h
    return hrefs[0] if len(hrefs) == 1 else None


def fecha_del_nombre(url):
    """Fecha de publicación a partir del nombre del fichero; si no se reconoce, la de hoy."""
    nombre = url.rsplit("/", 1)[-1]
    m = re.search(r"(\d{2})[-_.]?(\d{2})[-_.]?(\d{4}|\d{2})(?!\d)", nombre)
    if m:
        d, mth, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return dt.date(y, mth, d).isoformat()
        except ValueError:
            pass
    return dt.date.today().isoformat()


API = "https://apps.fomento.gob.es/preciogasoleo/back/GetPreciosGasoleo"
API_DESDE = dt.date(2020, 1, 7)       # primera fecha que admite la calculadora oficial
OFICIAL_DESDE = dt.date(2026, 1, 1)   # desde aquí manda la calculadora oficial


def api_precios(inferior_mma):
    """{fecha: (pai, precio)} de la calculadora oficial. El servicio rechaza una fecha
    final posterior a la última publicada y dice cuál es («No hay datos a partir de dd/mm/aaaa»)."""
    # La aplicación abre una sesión (GetEntorno) antes de pedir precios: se hace igual, guardando sus cookies
    import http.cookiejar
    abridor = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    cab = {**HEADERS, "Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
           "Origin": "https://apps.fomento.gob.es",
           "Referer": "https://apps.fomento.gob.es/preciogasoleo/angular_proyecto/client/gasoleoCambio"}
    abridor.open(urllib.request.Request(API.replace("GetPreciosGasoleo", "GetEntorno") + "?withCredentials=true",
                                        data=b"{}", method="POST", headers=cab), timeout=60).read()
    hasta = dt.date.today()
    for _ in range(3):
        cuerpo = json.dumps({"fechaContrato": API_DESDE.isoformat() + "T00:00:00.000Z",
                             "fechaTransporte": hasta.isoformat() + "T00:00:00.000Z",
                             "inferiorMMA": inferior_mma}).encode()
        req = urllib.request.Request(API + "?withCredentials=true", data=cuerpo, method="POST", headers=cab)
        with abridor.open(req, timeout=60) as r:
            texto = r.read().decode("utf-8")
        j = json.loads(texto)
        if j.get("precios"):
            return {dt.date.fromisoformat(p["fecha"][:10]): (p.get("pai"), p.get("precio")) for p in j["precios"]}
        m = re.search(r"a partir de (\d{2})/(\d{2})/(\d{4})", j.get("mensajeInformativo") or "")
        if not m:
            raise RuntimeError(f"Respuesta inesperada de la calculadora oficial: {texto[:300]}")
        hasta = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    raise RuntimeError("La calculadora oficial no devolvió precios")


def combinar_oficial(filas):
    """Añade a las filas de la Excel el Pmed y las fechas de la calculadora oficial (desde 2026)."""
    try:
        ge, lt = api_precios(False), api_precios(True)
    except Exception as e:  # noqa: BLE001
        print(f"Aviso: no se pudo consultar la calculadora oficial ({e}); se usa solo la Excel")
        return filas, None
    por_serial = {f[0]: f for f in filas}
    nuevas = 0
    for fecha, (pai, precio_ge) in sorted(ge.items()):
        if fecha < OFICIAL_DESDE or fecha not in lt:
            continue
        serial = (dt.datetime(fecha.year, fecha.month, fecha.day) - EPOCH).days
        precio_lt = lt[fecha][1]
        if serial in por_serial:
            fila = por_serial[serial]
            fila[6], fila[7] = round(precio_ge, 7), round(precio_lt, 7)
            if fila[4] is None and pai is not None:
                fila[4] = round(pai, 7)
        else:
            por_serial[serial] = [serial, None, None, None, None if pai is None else round(pai, 7),
                                  None, round(precio_ge, 7), round(precio_lt, 7)]
            nuevas += 1
    ultima = max(ge)
    print(f"Calculadora oficial: {len(ge)} fechas, última del {ultima:%d/%m/%Y}; {nuevas} fechas que no están en la Excel")
    return [por_serial[k] for k in sorted(por_serial)], ultima.isoformat()


def main():
    html = descargar(PAGINA).decode("utf-8", "replace")
    enlace = buscar_enlace(html)
    if not enlace:
        print("No encuentro el enlace a la Excel en la página del Ministerio", file=sys.stderr)
        sys.exit(1)
    url = enlace if enlace.startswith("http") else BASE + enlace
    fecha_fichero = fecha_del_nombre(url)
    print("Excel publicada:", url)

    filas = leer_excel(descargar(url))
    ultima = (EPOCH + dt.timedelta(days=filas[-1][0])).strftime("%d/%m/%Y")
    print(f"Leídas {len(filas)} semanas; última del {ultima}")
    filas, ultima_oficial = combinar_oficial(filas)

    anterior = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
    if ultima_oficial is None and anterior.get("officialDate"):
        print("Sin la calculadora oficial no se toca data.json, para no perder sus datos")
        return
    cambio = (anterior.get("rows") != filas or anterior.get("fileDate") != fecha_fichero
              or anterior.get("officialDate") != ultima_oficial)

    nuevo = {
        "fileDate": fecha_fichero,
        "source": url,
        "officialSource": API if ultima_oficial else None,
        "officialDate": ultima_oficial,
        "checkedAt": int(time.time() * 1000) if cambio else anterior.get("checkedAt"),
        "rows": filas,
    }
    if cambio:
        DATA.write_text(json.dumps(nuevo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print("data.json actualizado")
    else:
        print("Sin cambios: los datos ya estaban al día")


if __name__ == "__main__":
    main()
