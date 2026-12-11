"""
Texto de los eventos de Calendar: título y descripción (de lo más urgente a lo menos).

Funciones puras.
"""
from __future__ import annotations

from datetime import date

from .config import Config
from .reglas import es_hora_valida, hora_salida, llegada_prevista, personas_que_duermen, sale_antes

DIAS_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def etiqueta_limpieza(l: dict | None) -> str:
    if not l:
        return ""
    return "[LIMPIEZA OK]" if l["ok"] else "[ALERTA LIMPIEZA / AJUSTE HORARIO]"


def lineas_limpieza(l: dict | None, cfg: Config) -> list[str]:
    """Ventana para limpiar entre la salida del huésped anterior y la entrada de este (o el aviso si no cabe)."""
    if not l:
        return []
    cuando = ("ese día" if l["mismo_dia"] else f"el {fecha_corta_es(l['dia_salida'])}" if l.get("dia_salida")
              else "el día anterior")
    a_las = f" a las {l['salida']}" if l["salida"] != "00:00" or l["mismo_dia"] else ""
    if l["ok"]:
        return [f"🧹 Limpieza: {fecha_corta_es(l['dia'])} de {l['desde']} a {l['hasta']}"
                f" (el huésped anterior sale {cuando}{a_las})"]
    return [f"⚠️ LIMPIEZA: no caben {cfg.limpieza_duracion_min // 60} h entre las {cfg.limpieza_inicio} y las"
            f" {cfg.limpieza_fin} ({l['motivo']}). Pide al huésped anterior que salga antes o a este que"
            " llegue más tarde."]


def titulo_entrada(e: dict, limpieza: dict | None, cfg: Config) -> str:
    """'🟢 ENTRADA Torrecilla · [LIMPIEZA OK] · 3 pers · llega 18:30 · ⏰ pide entrar 12:00 · 🛋️ sofá cama · 🍼 cuna'"""
    return _titulo(e, ["🟢 ENTRADA " + _nombre(e), etiqueta_limpieza(limpieza), *_detalles_entrada(e, cfg)])


def titulo_salida(e: dict, cfg: Config) -> str:
    """'🔴 SALIDA Torrecilla · sale 11:00' (o 'sale 13:00 ✅' si el anfitrión lo ha acordado)."""
    return _titulo(e, ["🔴 SALIDA " + _nombre(e), _sale(e, cfg)])


def titulo_relevo(sale: dict, e: dict, limpieza: dict | None, cfg: Config) -> str:
    """
    El huésped de `sale` se va el día que llega el de `e`, en el mismo piso:
    '🔄 SALIDA Y ENTRADA Torrecilla · [LIMPIEZA OK] · sale 11:00 · 3 pers · llega 18:30 · ⏰ pide entrar 12:00 · 🍼 cuna'
    """
    return _titulo(e, ["🔄 SALIDA Y ENTRADA " + _nombre(e), etiqueta_limpieza(limpieza), _sale(sale, cfg),
                       *_detalles_entrada(e, cfg)])


def _detalles_entrada(e: dict, cfg: Config) -> list[str]:
    """Lo que dice el título de la entrada después de la limpieza: personas, hora, petición de entrar antes, sofá, cuna."""
    partes = [_personas(e)]
    if e.get("acuerdo_entrada"):
        partes.append(f"entra {e['acuerdo_entrada']} ✅")
    else:
        # Si dice que llega antes de la hora de entrada, eso va como petición, no como hora de llegada
        if e["hora_llegada"] and llegada_prevista(e, cfg) == e["hora_llegada"]:
            partes.append("llega " + e["hora_llegada"])
        if e.get("entrada_anticipada"):
            partes.append("⏰ pide entrar " + (e["entrada_anticipada"] if es_hora_valida(e["entrada_anticipada"]) else "antes"))
    if e["sofa"] and e["sofa"]["v"]:
        partes.append("🛋️ sofá cama")
    if e["cuna"] and e["cuna"]["v"]:
        partes.append("🍼 cuna")
    return partes


def _sale(e: dict, cfg: Config) -> str:
    """'sale 11:00', 'sale 13:00 ✅' (acordada) o 'sale 20/11 20:00' (se va un día antes)."""
    if sale_antes(e):
        return " ".join(x for x in ("sale", fecha_corta_es(e["dia_salida"]), hora_salida(e, cfg)) if x)
    return "sale " + hora_salida(e, cfg) + (" ✅" if e.get("acuerdo_salida") else "")


def _cuando_sale(e: dict, cfg: Config) -> str:
    """'jue 26/11 a las 11:00', o 'mar 01/12 a las 20:00 (se va antes: la reserva acaba el mié 02/12)'."""
    if not sale_antes(e):
        return f"{fecha_dia_es(e['checkout'])} a las {hora_salida(e, cfg)}"
    hora = f" a las {hora_salida(e, cfg)}" if hora_salida(e, cfg) else ""
    return f"{fecha_dia_es(e['dia_salida'])}{hora} (se va antes: la reserva acaba el {fecha_dia_es(e['checkout'])})"


def _nombre(e: dict) -> str:
    return e["alias"] or e["alojamiento"] or "Airbnb"


def _personas(e: dict) -> str:
    return f"{e['total']} pers" if e["total"] else ""


def _titulo(e: dict, partes: list[str]) -> str:
    t = " · ".join(p for p in partes if p)
    return "❌ CANCELADA · " + t if e["cancelada"] else t


PETICIONES_HORARIO = {"entrada": ("entrada_anticipada", "⏰", "ENTRAR ANTES"),
                      "salida": ("salida_tardia", "⌛", "SALIR DESPUÉS")}


def aviso_horario(e: dict, tipo: str) -> str | None:
    """'⏰ PIDE ENTRAR ANTES (a las 12:00). Si lo aceptas, escribe arriba: #entrada 12:00', o None sin petición pendiente."""
    campo, icono, texto = PETICIONES_HORARIO[tipo]
    pedida = e.get(campo)
    if not pedida or e.get(f"acuerdo_{tipo}"):
        return None
    hora = pedida if es_hora_valida(pedida) else "HH:MM"
    cuando = f"a las {pedida}" if es_hora_valida(pedida) else "sin hora concreta"
    return f"{icono} PIDE {texto} ({cuando}). Si lo aceptas, escribe arriba: #{tipo} {hora}"


def lineas_locker(e: dict, tipo: str) -> list[str]:
    """
    '🔑 Locker: https://…': en la salida, donde deja la llave limpieza; en la entrada, de donde la recoge el huésped (el
    link que le manda el anfitrión); en el relevo, las dos cosas el mismo día. Con locker compartido (ver
    Calendario._preparar), si el otro alojamiento no tiene huésped el día en que se deja la llave, van los dos links: en
    la salida o el relevo, cuál probar primero; en la entrada siguiente, que se compruebe en cuál se dejó.
    """
    if not e.get("locker"):
        return []
    c = e.get("locker_compartido")
    if not c:
        return ["🔑 Locker: " + e["locker"]]
    dejada = c.get("al_entrar")
    probar = (f"{c['con']} no tiene huésped y su llave puede estar en uno de los dos. Prueba {c['nombre']} y, si está "
              f"ocupado, {c['nombre_alternativo']}. Avisa al anfitrión de cuál has usado")
    if tipo == "salida" and c.get("al_salir"):
        texto = probar + "."
    elif tipo == "relevo" and dejada:
        texto = probar + ": es el que hay que mandar al huésped que entra."
    elif tipo == "entrada" and dejada:
        texto = (f"⚠️ el {fecha_corta_es(dejada)} limpieza deja la llave en {c['nombre']} o en {c['nombre_alternativo']} "
                 f"({c['con']} no tiene huésped ese día). Comprueba en cuál antes de mandar el link.")
    else:
        return [f"🔑 Locker ({c['nombre']}): {e['locker']}"]
    return [f"🔑 Locker: {texto}", f"   • {c['nombre']}: {e['locker']}",
            f"   • {c['nombre_alternativo']}: {c['alternativo']}"]


def descripcion_salida(e: dict, cfg: Config) -> str:
    """La petición de salir más tarde, si está pendiente, la hora de salida y el locker: lo demás está en la entrada."""
    if e["cancelada"]:
        return ""
    return _unir([[aviso_horario(e, "salida")], [_linea_salida(e, cfg)], lineas_locker(e, "salida")])


def descripcion_entrada(e: dict, limpieza: dict | None, cfg: Config) -> str:
    """
    Debajo del título, de lo más urgente a lo menos:
      1. Avisos (solo si los hay): limpieza que no cabe, petición de entrar antes pendiente, mensajes sin analizar.
      2. Datos de la reserva: llegada y salida previstas, sofá cama, cuna y ventana de limpieza.
      3. Peticiones del huésped.
      4. Locker.
      y al final, el huésped y el código de la reserva.
    Las horas son las que valen en el calendario: lo que pida el huésped fuera del horario va en los avisos.
    No se repite el alojamiento, que ya está en el título.
    """
    # Las etiquetas #entrada / #salida las escribe el anfitrión en su parte de la descripción
    # (encima de la línea automática); el script las lee pero no las reescribe.
    bloques = []
    if not e["cancelada"]:
        bloques += [[*_aviso_limpieza(limpieza, cfg), aviso_horario(e, "entrada"), _aviso_sin_analizar(e)],
                    _datos_entrada(e, cfg) + _limpieza_ok(limpieza, cfg),
                    _peticiones(e),
                    lineas_locker(e, "entrada")]
    return _unir([*bloques, ["👤 " + _quien(e)], _nota_desde_mensaje(e)])


def descripcion_relevo(sale: dict, e: dict, limpieza: dict | None, cfg: Config) -> str:
    """
    Avisos de los dos huéspedes, quién sale y a qué hora, la limpieza, quién entra con sus datos y peticiones, y el
    locker: donde deja la llave limpieza y la recoge el que entra. El relevo solo existe si ninguna de las dos reservas
    está cancelada.
    """
    return _unir([[aviso_horario(sale, "salida"), aviso_horario(e, "entrada"), *_aviso_limpieza(limpieza, cfg),
                   _aviso_sin_analizar(sale, e)],
                  ["🔴 SALE: " + _quien(sale), _linea_salida(sale, cfg)],
                  _limpieza_ok(limpieza, cfg),
                  ["🟢 ENTRA: " + _quien(e), *_datos_entrada(e, cfg)],
                  _peticiones(e),
                  lineas_locker(e, "relevo"),
                  _nota_desde_mensaje(e)])


def _aviso_limpieza(l: dict | None, cfg: Config) -> list[str]:
    return lineas_limpieza(l, cfg) if l and not l["ok"] else []


def _limpieza_ok(l: dict | None, cfg: Config) -> list[str]:
    return lineas_limpieza(l, cfg) if l and l["ok"] else []


def _aviso_sin_analizar(*estados: dict) -> str | None:
    if any(e.get("sin_analizar") or any(n["t"].startswith("⚠️") for n in e.get("notas") or []) for e in estados):
        return "⚠️ Hay mensajes sin analizar por la IA: revísalos en Yahoo Mail."
    return None


def _linea_salida(e: dict, cfg: Config) -> str:
    acordada = " (acordada)" if e.get("acuerdo_salida") else ""
    return f"🕒 Salida: {_cuando_sale(e, cfg)}{acordada}"


def linea_personas(e: dict) -> str:
    """'👥 Entran: 3 personas (2 adultos, 1 bebé)': el equipo de limpieza prepara las toallas y las camas con esto."""
    if not e["total"] and not e["adultos"]:
        return "👥 Entran: ? personas (la reserva no lo dice: pregúntalo antes de preparar el piso)"
    total = e["total"] or e["adultos"]
    detalle = texto_personas(e).removeprefix(str(total)).strip()
    return f"👥 Entran: {total} {'persona' if total == 1 else 'personas'}" + (f" {detalle}" if detalle else "")


def _datos_entrada(e: dict, cfg: Config) -> list[str]:
    return [linea_personas(e),
            f"🕒 Llegada: {fecha_dia_es(e['checkin'])} a las {llegada_prevista(e, cfg)}   ·   "
            f"Salida: {_cuando_sale(e, cfg)}",
            "🛋️ Sofá cama: " + _texto_marca(e, "sofa"),
            "🍼 Cuna: " + _texto_marca(e, "cuna")]


def _peticiones(e: dict) -> list[str]:
    return ["📝 Peticiones:"] + ["   • " + x for x in e["peticiones"]] if e["peticiones"] else []


def _quien(e: dict) -> str:
    return f"{e['huesped'] or '?'} · Código {e['codigo'] or 'desconocido'}"


def _nota_desde_mensaje(e: dict) -> list[str]:
    if not e.get("desde_mensaje"):
        return []
    return ["ℹ️ Evento creado a partir de un mensaje del huésped: no se encontró la confirmación de "
            "la reserva, así que pueden faltar datos (código, nº de personas…). Se completará si llega."]


def _unir(bloques: list[list[str | None]]) -> str:
    """Bloques separados por una línea en blanco; las líneas vacías (None) y los bloques sin nada se omiten."""
    return "\n\n".join("\n".join(l for l in b if l) for b in bloques if any(b))


def _texto_marca(e: dict, campo: str) -> str:
    m = e[campo]
    if not m:
        return "no"
    return ("SÍ" if m["v"] else "no") + " (" + texto_fuente(e, campo) + ")"


def texto_personas(e: dict) -> str:
    """'3 (2 adultos, 1 bebé)'"""
    if not e["total"] and not e["adultos"]:
        return "?"
    total = e["total"] or e["adultos"]
    if e["adultos"] is None:
        return str(total)

    def plural(n, s, pl):
        return f"{n} {s if n == 1 else pl}"
    p = []
    if e["adultos"]:
        p.append(plural(e["adultos"], "adulto", "adultos"))
    if e["ninos"]:
        p.append(plural(e["ninos"], "niño", "niños"))
    if e["bebes"]:
        p.append(plural(e["bebes"], "bebé", "bebés"))
    if e["mascotas"]:
        p.append(plural(e["mascotas"], "mascota", "mascotas"))
    return f"{total} ({', '.join(p)})"


def texto_fuente(e: dict, campo: str) -> str:
    m = e[campo]
    if not m:
        return ""
    if m["f"] == "huesped":
        return "lo indica el huésped" if m["v"] else "el huésped indica que no lo necesita"
    if m["f"] == "palabras":
        return "posible (detectado por palabra clave, revisar el mensaje)"
    if campo == "cuna":
        return f"{e['bebes']} {'bebé' if e['bebes'] == 1 else 'bebés'} en la reserva"
    return f"{personas_que_duermen(e)} personas, más que las camas fijas del alojamiento"


def fecha_larga_es(iso: str | None) -> str:
    """'2026-11-26' → 'jueves 26/11/2026'"""
    if not iso:
        return "?"
    d = date.fromisoformat(iso)
    return f"{DIAS_ES[d.weekday()]} {d:%d/%m/%Y}"


def fecha_dia_es(iso: str | None) -> str:
    """'2026-11-26' → 'jue 26/11'"""
    if not iso:
        return "?"
    d = date.fromisoformat(iso)
    return f"{DIAS_ES[d.weekday()][:3]} {d:%d/%m}"


def fecha_corta_es(iso: str | None) -> str:
    """'2026-11-26' → '26/11'"""
    return f"{date.fromisoformat(iso):%d/%m}" if iso else "?"
