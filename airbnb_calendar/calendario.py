"""
Google Calendar (API REST v3) con una cuenta de servicio.

Cada reserva = DOS eventos cortos con hora (PARTES): la ENTRADA, el día de llegada, y la SALIDA,
el día de salida, a la hora estándar o a la acordada (reglas.hora_evento). Así Calendar no los
dibuja en la franja de todo el día, como hace con los eventos de más de 24 h. Si el
huésped anterior del mismo alojamiento sale ese día (o el anterior), el título de la
entrada lleva [LIMPIEZA OK] o [ALERTA LIMPIEZA / AJUSTE HORARIO].

Relevo: si el huésped anterior sale el mismo día que entra este, en el mismo alojamiento, su
salida y esta entrada son un solo evento, a la hora estándar de salida o a su #salida. Es de la
reserva que entra (su parte es 'relevo' y ocupa el hueco de la entrada) y lleva una copia
del estado de la que sale (airbnb_saliente_*), que no tiene evento de salida mientras dure:
la encuentra por alojamiento y fecha ('sale_en') y solo lo lee. Únicamente la reserva que
entra junta y separa el relevo (_juntar_o_separar).

Los eventos llevan las mismas propiedades privadas (no visibles en el calendario)
para encontrarlos después, el estado completo de la reserva en JSON (si se borra uno, se
reconstruye desde el otro), su parte (airbnb_parte) y una marca de origen (airbnb_origen)
que permite borrarlos todos sin tocar otros eventos. Un evento sin parte es del formato
anterior (uno por estancia): hace de entrada y se convierte al escribirlo.

Cambios a mano: el script recuerda (airbnb_escrito) lo último que escribió en cada
campo. Si el anfitrión cambia el color o la ubicación, ese campo ya no se toca. Lo que añade al título (un nombre,
p. ej. '(Caro H)🔴 SALIDA ...') se guarda aparte (Mano) y el título automático se sigue actualizando; si cambia el
propio título automático, el título es suyo y ya no se toca.
Un evento movido a mano se queda donde lo dejaron mientras su hora calculada no cambie (otro día, una etiqueta, un
relevo que se junta o se separa); si cambia, va a la nueva. Una hora acordada solo se fija escribiendo
'#entrada HH:MM' o '#salida HH:MM' en los eventos de la reserva (en el relevo, #salida es
del huésped que sale y #entrada del que entra: PARTES). La descripción tiene
dos partes separadas por SEPARADOR: lo de encima es del anfitrión y se conserva siempre;
lo de debajo es automático (si lo edita, la descripción pasa a ser suya).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from html import escape as html_escape
from html import unescape
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import formato, reglas
from .config import Alojamiento, Config
from .parser import clave_normalizada

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/calendar/v3/calendars/{cal}/events"
ALCANCE = "https://www.googleapis.com/auth/calendar.events"

P_ORIGEN = "airbnb_origen"            # marca de los eventos creados por este script
ORIGEN = "airbnb-calendar"
P_TIPO = "airbnb_tipo"                # 'reserva'
P_PARTE = "airbnb_parte"              # 'entrada' | 'salida' | 'relevo'
P_CODIGO = "airbnb_codigo"
P_ALOJAMIENTO = "airbnb_alojamiento"  # hash del nombre normalizado (los valores de filtro deben ser simples)
P_CHECKIN = "airbnb_checkin"
P_CHECKOUT = "airbnb_checkout"
P_LIMPIEZA = "airbnb_limpieza"        # última evaluación de la limpieza (para no reescribir si no cambia)
P_ESTADO = "airbnb_estado_"           # JSON del estado en trozos: airbnb_estado_n (cuántos), airbnb_estado_0, _1, ...
P_SALIENTE = "airbnb_saliente_"       # en el relevo, el de la reserva que sale (igual, en trozos)
P_ESCRITO = "airbnb_escrito"          # huella de lo último que escribió el script (detecta cambios a mano)
P_MANO = "airbnb_titulo_mano"         # lo que añadió el anfitrión al título (Mano en JSON; sin nada, no está)
# Formato de la descripción: 'html' (_html, con los links en <a href>). Los eventos sin él (texto plano) se reescriben
# una vez al revisarlos (recalcular, al final de cada ejecución, los de los próximos 30 días)
P_FORMATO = "airbnb_formato"
FORMATO = "html"
HORAS = ("inicio", "fin")              # campos de la hora del evento en airbnb_escrito
# La descripción tiene dos partes: lo que escribe el anfitrión (encima) y lo automático (debajo)
SEPARADOR = "—— Airbnb · automático (escribe tus notas encima de esta línea) ——"
TAM_TROZO = 900                       # los valores de una propiedad admiten hasta 1024 caracteres
REINTENTABLES = {429, 500, 502, 503, 504}
ESPERAS_S = (2, 5, 15)                # backoff ante cortes momentáneos de Google


@dataclass(frozen=True)
class Vista:
    """Lo que hace falta para escribir los eventos de una reserva: su estado, la que sale del alojamiento el día que
    entra (o el anterior), con sus eventos, y la limpieza entre las dos."""
    e: dict
    sale: dict | None = None
    limpieza: dict | None = None
    eventos_sale: dict | None = None

    @classmethod
    def de(cls, e: dict, anterior: tuple[dict, dict] | None, cfg: Config) -> Vista:
        """anterior: (eventos, estado) de la que sale."""
        eventos_sale, sale = anterior or (None, None)
        return cls(e, sale, reglas.evaluar_limpieza(sale, e, cfg), eventos_sale)

    @property
    def relevo(self) -> bool:
        return reglas.es_relevo(self.sale, self.e)


@dataclass(frozen=True)
class Parte:
    hueco: str                                      # dónde va en los eventos de la reserva: 'entrada' | 'salida'
    fecha: str                                      # campo del estado con el día del evento
    hora: Callable[[Vista, Config], str]           # la de inicio: todos duran duracion_evento_min
    titulo: Callable[[Vista, Config], str]
    descripcion: Callable[[Vista, Config], str]
    color: str                                      # clave de [calendario.colores]
    con_limpieza: bool                              # la limpieza solo importa al huésped que entra
    # Las etiquetas #entrada / #salida que cuentan en su evento: las de su reserva y, en el relevo, las del huésped que
    # sale, que solo lee esas. Si dos eventos dicen otra hora, manda el que la muestra: el de la 1.ª
    etiquetas: tuple[str, ...]
    etiquetas_sale: tuple[str, ...] = ()

    @property
    def etiqueta_inicio(self) -> str:
        """La que fija su hora de inicio."""
        return (self.etiquetas_sale or self.etiquetas)[0]


PARTES = {
    "entrada": Parte(hueco="entrada", fecha="checkin", hora=lambda v, cfg: reglas.hora_evento(v.e, "entrada", cfg),
                     titulo=lambda v, cfg: formato.titulo_entrada(v.e, v.limpieza, cfg),
                     descripcion=lambda v, cfg: formato.descripcion_entrada(v.e, v.limpieza, cfg),
                     color="reserva", con_limpieza=True, etiquetas=("entrada", "salida")),
    "salida": Parte(hueco="salida", fecha="checkout", hora=lambda v, cfg: reglas.hora_evento(v.e, "salida", cfg),
                    titulo=lambda v, cfg: formato.titulo_salida(v.e, cfg),
                    descripcion=lambda v, cfg: formato.descripcion_salida(v.e, cfg),
                    color="salida", con_limpieza=False, etiquetas=("salida", "entrada")),
    "relevo": Parte(hueco="entrada", fecha="checkin",
                    hora=lambda v, cfg: reglas.hora_evento(v.sale, "salida", cfg),
                    titulo=lambda v, cfg: formato.titulo_relevo(v.sale, v.e, v.limpieza, cfg),
                    descripcion=lambda v, cfg: formato.descripcion_relevo(v.sale, v.e, v.limpieza, cfg),
                    color="relevo", con_limpieza=True, etiquetas=("entrada",), etiquetas_sale=("salida",)),
}
# Al juntar o separar un relevo, cada línea con etiqueta pasa a un evento donde sigue siendo de su reserva
(DEL_QUE_ENTRA,), (DEL_QUE_SALE,) = PARTES["relevo"].etiquetas, PARTES["relevo"].etiquetas_sale


@dataclass(frozen=True)
class Mano:
    """Lo que el anfitrión añade al título automático: el texto de delante y el de detrás."""
    antes: str = ""
    despues: str = ""

    @classmethod
    def alrededor(cls, titulo: str, i: int, j: int) -> Mano:
        """Lo que hay en `titulo` delante y detrás de titulo[i:j]; los espacios sueltos o al final no cuentan."""
        return cls(titulo[:i] if titulo[:i].strip() else "", titulo[j:].rstrip())

    def __bool__(self) -> bool:
        return bool(self.antes or self.despues)

    def poner(self, titulo: str) -> str:
        return self.antes + titulo + self.despues

    def __add__(self, otra: Mano) -> Mano:
        """Lo de las dos, la primera delante, sin repetir un trozo que ya esté."""
        return Mano(_juntar(self.antes, otra.antes), _juntar(self.despues, otra.despues))


@dataclass(frozen=True)
class Notas:
    """
    Cambios en lo que escribió el anfitrión en un evento al juntar o separar un relevo: fuera las etiquetas de un tipo
    (#entrada / #salida, que pasan a ser de otra reserva) y dentro las líneas que lleguen de otro evento y aún no estén,
    y lo añadido al título del otro evento.
    """
    quitar: str | None = None
    anadir: str = ""
    titulo: Mano = Mano()

    def aplicar(self, texto: str) -> str:
        lineas = _sin_etiquetas(texto, self.quitar).splitlines() if self.quitar else texto.splitlines()
        tiene = {l.strip() for l in lineas}
        for l in self.anadir.splitlines():
            if l.strip() and l.strip() not in tiene:
                lineas.append(l)
                tiene.add(l.strip())
        return "\n".join(lineas).strip()

    def __add__(self, otras: Notas) -> Notas:
        return Notas(self.quitar or otras.quitar, "\n".join(filter(None, (self.anadir, otras.anadir))), self.titulo + otras.titulo)


class CalendarioInaccesible(RuntimeError):
    """El calendario entero no es accesible (ID incorrecto o no compartido con la cuenta de servicio).
    No es culpa de ningún correo: la ejecución se detiene sin contar fallos."""


def sesion_cuenta_servicio(json_credenciales: str):
    """Sesión HTTP autenticada con la cuenta de servicio (JSON completo de la clave)."""
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    try:
        info = json.loads(json_credenciales)
    except json.JSONDecodeError as e:
        raise SystemExit(f"GOOGLE_SERVICE_ACCOUNT_JSON no es un JSON válido ({e}). Pega en el secreto el "
                         "contenido COMPLETO del archivo .json de la clave, empezando por la llave de apertura.") from None
    cred = service_account.Credentials.from_service_account_info(info, scopes=[ALCANCE])
    return AuthorizedSession(cred)


class Calendario:
    def __init__(self, cfg: Config, sesion, dormir=time.sleep, creador: str | None = None):
        self.cfg = cfg
        self.sesion = sesion
        self.dormir = dormir
        self.creador = creador          # correo de la cuenta de servicio: reconoce los eventos sin marca de origen
        self.url = API.format(cal=quote(cfg.calendar_id, safe=""))
        self.tz = ZoneInfo(cfg.zona_horaria)
        self.stats = {"creados": 0, "actualizados": 0, "limpiezas_recalculadas": 0, "juntados": 0, "separados": 0}
        self._vivos: dict[str, dict] = {}       # ver _vivo
        self._estancias_leidas: dict[str, list[dict]] = {}   # ver _estancias
        self._guardando: dict | None = None     # la reserva que está guardando guardar_reserva

    # ------------------------------------------------------------------ lectura

    def comprobar_acceso(self) -> None:
        self._pedir("GET", self.url, params={"maxResults": 1})

    def buscar_eventos_reserva(self, codigo, alojamiento, checkin, checkout) -> dict:
        """Los eventos de la reserva (ver _eventos), por código y por alojamiento + entrada, con los del código primero."""
        candidatos = self._listar({P_CODIGO: codigo}) if codigo else []
        # También sin código: eventos creados desde un mensaje, o una parte que se quedó sin él si se cortó la
        # ejecución al ponérselo
        if alojamiento and checkin:
            ids = {ev["id"] for ev in candidatos}
            candidatos += [ev for ev in self._listar({P_ALOJAMIENTO: _hash(alojamiento), P_CHECKIN: checkin})
                           if ev["id"] not in ids]
        propios = [ev for ev in candidatos if _props(ev).get(P_TIPO) == "reserva"
                   and not (codigo and _props(ev).get(P_CODIGO) not in (None, codigo))]   # misma fecha, otra reserva
        return self._eventos(propios, {"codigo": codigo, "alojamiento": alojamiento, "checkin": checkin, "checkout": checkout})

    def _eventos(self, propios: list[dict], yo: dict | None = None, relevos: list[dict] | None = None) -> dict:
        """
        {'entrada': ev|None, 'salida': ev|None, 'sale_en': ev|None, 'sobrantes': [...]}: los eventos propios de una
        reserva, cada uno en el hueco de su parte (el relevo, en el de la entrada). Si hay varios para un hueco, vale el
        primero y los demás sobran: se borran al guardarla. 'sale_en' es el relevo en el que sale, que es de la reserva
        siguiente y solo se lee: el del alojamiento el día de su salida con su copia (si ahora sale otro día, un relevo
        antiguo ya no es suyo). Se busca entre `relevos` si ya están listados los de ese día; si no, en el calendario.
        yo: la reserva, si no tiene eventos propios.
        """
        eventos = {"entrada": None, "salida": None, "sale_en": None, "sobrantes": []}
        for ev in propios:
            parte = PARTES.get(_parte(ev))
            if parte and eventos[parte.hueco] is None:
                eventos[parte.hueco] = ev
            else:
                eventos["sobrantes"].append(ev)
        yo = _estado_propio(eventos) or yo
        if yo and yo["alojamiento"] and yo["checkout"]:
            if relevos is None:
                relevos = self._listar({P_ALOJAMIENTO: _hash(yo["alojamiento"]), P_CHECKIN: yo["checkout"], P_PARTE: "relevo"})
            eventos["sale_en"] = next((ev for ev in relevos if _sale_en(ev, yo)), None)
        return eventos

    def _agrupar(self, evs: list[dict], relevos: list[dict] | None = None) -> list[dict]:
        """
        Los eventos de cada reserva juntos (ver _eventos): por código o, si no lo hay, por alojamiento y fechas.
        relevos: los ya listados de los días en que salen. Una reserva que solo está en la copia de uno de ellos (se
        borraron sus eventos, o no están en el listado) también cuenta.
        """
        grupos: dict = {}
        for ev in evs:
            p = _props(ev)
            grupos.setdefault(p.get(P_CODIGO) or (p.get(P_ALOJAMIENTO), p.get(P_CHECKIN), p.get(P_CHECKOUT)), []).append(ev)
        reservas = [self._eventos(g, relevos=relevos) for g in grupos.values()]
        con_relevo = {id(eventos["sale_en"]) for eventos in reservas}
        return reservas + [self._eventos([], sale, [ev]) for ev in relevos or []
                           if id(ev) not in con_relevo and (sale := _estado_guardado(ev, P_SALIENTE))]

    def eventos_propios(self, hasta: date | None = None) -> list[dict]:
        """
        Los eventos de reservas creados por este script: con su marca de origen o, los de las primeras versiones (sin
        marca), creados por la cuenta de servicio. Con `hasta`, solo los de reservas que terminaron antes de ese día.
        """
        # Los eventos sin marca no se pueden filtrar por propiedad: se lista todo y se filtra aquí
        rango = {"timeMax": datetime.combine(hasta, datetime.min.time(), self.tz).isoformat()} if hasta else {}
        evs = [ev for ev in self._listar({}, **rango)
               if self._es_propio(ev) and (hasta is None or _terminado(ev, hasta, self.tz))]
        return sorted(evs, key=_inicio)

    def _es_propio(self, ev: dict) -> bool:
        if _props(ev).get(P_ORIGEN) == ORIGEN:
            return _props(ev).get(P_TIPO) == "reserva"          # doble comprobación antes de borrar nada
        return self.creador is not None and (ev.get("creator") or {}).get("email") == self.creador

    def eventos_del_tramo(self, desde: date, hasta: date) -> list[dict]:
        """Todos los eventos del calendario que hay entre esos días (sin incluir `hasta`), también los borrados y los puestos a
        mano."""
        rango = {"timeMin": datetime.combine(desde, datetime.min.time(), self.tz).isoformat(),
                 "timeMax": datetime.combine(hasta, datetime.min.time(), self.tz).isoformat()}
        return sorted(self._listar({}, borrados=True, **rango), key=_inicio)

    def _listar(self, filtros: dict, borrados: bool = False, **extra) -> list[dict]:
        params = [("privateExtendedProperty", f"{k}={v}") for k, v in filtros.items()]
        params += [("singleEvents", "true"), ("showDeleted", str(borrados).lower()), ("maxResults", "250"), *extra.items()]
        items, token = [], None
        while True:
            r = self._pedir("GET", self.url, params=params + ([("pageToken", token)] if token else []))
            items += map(self._vivo, r.get("items", []))
            token = r.get("nextPageToken")
            if not token:
                return items

    def _vivo(self, ev: dict) -> dict:
        """
        El objeto de ese evento, al día con lo último leído o escrito. Hay uno por evento: los grupos de eventos de
        cada reserva lo comparten, así que lo que escribe una reserva en el evento de otra (al juntar o separar un
        relevo) lo ve la otra al escribirlo después, aunque lo haya leído antes (recalcular) o por otra búsqueda.
        """
        vivo = self._vivos.setdefault(ev["id"], ev)
        if vivo is not ev:
            vivo.clear()
            vivo.update(ev)
        return vivo

    # ---------------------------------------------------------------- escritura

    def guardar_reserva(self, estado: dict, eventos: dict, alojamiento: Alojamiento | None) -> dict:
        """Crea o actualiza los eventos de la reserva y pone al día las reservas que dependen de ella."""
        if not estado["checkin"]:
            return eventos
        antes = leer_estado(eventos)
        # Las fechas de esta reserva cuentan ya para el locker compartido. Lo que cambie en las del otro alojamiento
        # lo pone al día el recálculo del final de cada ejecución
        self._estancias_leidas, self._guardando = {}, estado
        try:
            self._poner_al_dia(eventos, self._vista(estado), forzar=True)
            self._actualizar_siguientes(estado, antes)
        finally:
            self._estancias_leidas, self._guardando = {}, None
        return eventos

    def _vista(self, estado: dict) -> Vista:
        return Vista.de(estado, self._reserva_anterior(estado), self.cfg)

    def _borrar_sobrantes(self, eventos: dict) -> None:
        for sobrante in eventos["sobrantes"]:
            self.borrar_evento(sobrante)
            log.info("Evento duplicado de la reserva eliminado: %s", sobrante.get("summary"))
        eventos["sobrantes"] = []

    def _escribir(self, eventos: dict, parte: str, v: Vista,
                  contador: str = "actualizados", notas: Notas | None = None) -> None:
        """Crea el evento de esa parte de la reserva o lo reescribe (sin tocar lo cambiado a mano)."""
        hueco = PARTES[parte].hueco
        ev = eventos[hueco]
        cuerpo = self._cuerpo(ev, parte, v, notas)
        if ev is None:
            eventos[hueco] = self._vivo(self._pedir("POST", self.url, json=cuerpo))
            self.stats["creados"] += 1
            log.info("Evento creado: %s (%s)", cuerpo["summary"], cuerpo["start"]["dateTime"][:16])
        else:
            eventos[hueco] = self._vivo(self._pedir("PATCH", f"{self.url}/{ev['id']}", json=cuerpo))
            self.stats[contador] += 1
            log.info("Evento actualizado: %s", eventos[hueco].get("summary") or ev.get("summary"))

    def _cuerpo(self, ev: dict | None, parte: str, v: Vista, notas: Notas | None = None) -> dict:
        """
        Lo que hay que escribir en el evento de esa parte (para PATCH o POST). Lo que el anfitrión haya cambiado a
        mano desde la última escritura del script (color, ubicación, el título automático o la parte automática de la
        descripción) NO se toca; su parte de la descripción (encima del separador) se conserva siempre, salvo los cambios de
        `notas`, y lo que añada al título se queda alrededor del título automático. La hora es la calculada (con los
        acuerdos #entrada / #salida), salvo en un evento movido a mano mientras esa hora no cambie o pasado a día completo.
        """
        p = PARTES[parte]
        limpieza = v.limpieza if p.con_limpieza else None
        self._preparar(v.e)
        previo = _escrito(ev)
        actual, manual = self._leer_evento(ev)
        if actual.get("location") and "location" not in previo:
            previo["location"] = _h(None)          # antes el script no escribía la ubicación: la que haya es del anfitrión
        nuevo_manual = notas.aplicar(manual) if notas else manual
        auto = p.titulo(v, self.cfg)
        propia = _mano_titulo(ev, auto)
        if propia is None and _parte(ev) != parte:
            # Un título del anfitrión no vale para otra parte (un relevo que se junta o se separa): pasa a sus notas
            nuevo_manual, propia = Notas(anadir=_linea_del_titulo(ev)).aplicar(nuevo_manual), Mano()
        mano = ((notas.titulo if notas else Mano()) + propia) if propia is not None else None

        dia_completo = bool(ev and (ev.get("start") or {}).get("date"))

        inicio = datetime.fromisoformat(f"{v.e[p.fecha]}T{p.hora(v, self.cfg)}")
        fin = inicio + timedelta(minutes=self.cfg.duracion_evento_min)
        color = ("cancelada" if v.e["cancelada"] else
                 "alerta_limpieza" if limpieza and not limpieza["ok"] else p.color)
        alojamiento = self.cfg.alojamiento_por_nombre(v.e["alojamiento"])
        nuevo = {"summary": (mano or Mano()).poner(auto), "colorId": self.cfg.colores[color],
                 "location": alojamiento.direccion if alojamiento and alojamiento.direccion else None,
                 # Sin \xa0, que al leer el HTML de la descripción (_texto_plano) vuelve como espacio y cambiaría la huella
                 "inicio": _local(inicio), "fin": _local(fin), "auto": p.descripcion(v, self.cfg).replace("\xa0", " ")}
        # Movido a mano: se queda mientras sea la misma parte y su hora calculada sea la que se escribió. Inicio y fin van
        # juntos, para que el fin nunca quede antes del inicio
        movido = (_parte(ev) == parte and any(k in previo and _h(actual.get(k)) != previo[k] for k in HORAS)
                  and all(_h(nuevo[k]) == previo.get(k) for k in HORAS))

        def respetado(k: str) -> bool:
            if k in HORAS:
                # Pasado a día completo a mano: Calendar no admite mezclar fecha con fecha y hora
                return dia_completo or movido
            if k == "summary":
                return mano is None
            return k in previo and _h(actual.get(k)) != previo[k]     # cambiado a mano desde la última escritura
        escrito, cuerpo = {}, {}
        for k, val in nuevo.items():
            if val is None:
                continue
            if respetado(k):
                escrito[k] = previo.get(k, _h(actual.get(k)))   # se respeta (y lo seguirá siendo)
                if k == "auto" and nuevo_manual != manual:
                    # La descripción es del anfitrión, pero una etiqueta que pasa a ser de otra reserva no se queda
                    cuerpo["description"] = _descripcion(nuevo_manual, actual["auto"])
                continue
            escrito[k] = _h(val)
            if k in HORAS:
                d = datetime.fromisoformat(val)
                cuerpo["start" if k == "inicio" else "end"] = {"dateTime": d.isoformat(), "timeZone": self.cfg.zona_horaria}
            elif k == "auto":
                cuerpo["description"] = _descripcion(nuevo_manual, val)
            else:
                cuerpo[k] = val
        props = self._propiedades(v, parte, limpieza, ev)
        guardar = _mano_guardada(ev) if mano is None else mano
        if guardar or P_MANO in _props(ev):
            props[P_MANO] = json.dumps([guardar.antes, guardar.despues], ensure_ascii=False) if guardar else None
        props[P_ESCRITO] = json.dumps(escrito, separators=(",", ":"))
        cuerpo["extendedProperties"] = {"private": props}
        return cuerpo

    def _leer_evento(self, ev: dict | None) -> tuple[dict, str]:
        """(valores actuales comparables con los que escribe el script, parte manual de la descripción)."""
        if not ev:
            return {}, ""
        desc = _texto_plano(ev.get("description") or "")
        if SEPARADOR in desc:
            manual, auto = desc.split(SEPARADOR, 1)
            manual, auto = manual.strip(), auto.lstrip("\n")
        elif _escrito(ev):
            manual, auto = desc.strip(), None      # el anfitrión quitó el separador: la descripción es suya
        else:
            # Evento del formato anterior: todo era automático salvo las etiquetas de acuerdo
            texto = re.sub(r"<[^>]+>", "\n", desc)
            manual = "\n".join(m.group(0) for m in reglas.ETIQUETA_ACUERDO.finditer(texto))
            auto = desc
        actual = {"summary": ev.get("summary"), "colorId": ev.get("colorId"), "location": ev.get("location"), "auto": auto,
                  "inicio": _local_evento(ev.get("start"), self.tz), "fin": _local_evento(ev.get("end"), self.tz)}
        return actual, manual

    def _preparar(self, estado: dict) -> None:
        """
        Datos que dependen de config.toml y de otras reservas: nombre corto y locker. Limpieza deja la llave en el
        locker al terminar, el día de salida, y el huésped siguiente la recoge el día de entrada con el link que le manda
        el anfitrión. Si el locker es compartido (Torrecilla y Buenavista: links Lavapies y Lavapies II) y el otro
        alojamiento no tiene huésped el día en que se deja la llave, la suya puede ocupar uno de los dos: ese día la
        salida (o el relevo) lleva los dos links, y la entrada siguiente avisa de comprobar en cuál se dejó.
        """
        alojamiento = self.cfg.alojamiento_por_nombre(estado["alojamiento"])
        if not alojamiento:
            return
        # El nombre corto siempre sale de config.toml (si se cambia allí, se corrigen todos los eventos)
        estado["alias"] = alojamiento.alias or alojamiento.nombre
        estado.pop("locker_coincide", None)          # de la regla anterior (locker alternativo si entraban el mismo día)
        estado["locker"], estado["locker_compartido"] = alojamiento.locker or None, None
        otro = self.cfg.alojamiento_por_nombre(alojamiento.locker_compartido_con)
        if not (otro and otro is not alojamiento and alojamiento.locker and alojamiento.locker_alternativo
                and estado["checkin"] and not estado["cancelada"]):
            return
        suyas = self._estancias(otro)
        # La llave que recoge este huésped la dejó limpieza tras la salida anterior en el alojamiento
        anterior = max((e for e in self._estancias(alojamiento)
                        if e["checkout"] <= estado["checkin"] and not reglas.misma_reserva(e, estado)),
                       key=lambda e: e["checkout"], default=None)
        al_salir = _dia_sin_huesped(suyas, estado) if estado["checkout"] else None
        estado["locker_compartido"] = {
            "con": otro.alias or otro.nombre,
            "nombre": alojamiento.locker_nombre or "normal", "alternativo": alojamiento.locker_alternativo,
            "nombre_alternativo": alojamiento.locker_alternativo_nombre or "alternativo",
            "al_salir": bool(al_salir),
            "al_entrar": _dia_sin_huesped(suyas, anterior) if anterior else None,
        }

    def _estancias(self, alojamiento: Alojamiento) -> list[dict]:
        """
        Los estados de las reservas no canceladas del alojamiento, con fechas: se leen del calendario una vez (hasta que
        guardar_reserva o recalcular_limpiezas empiezan de nuevo), y la que se está guardando va con sus datos nuevos.
        """
        clave = _hash(alojamiento.nombre)
        if clave not in self._estancias_leidas:
            # Los eventos se marcan con el nombre que trae el correo: puede ser uno de los antiguos del anuncio
            evs = [ev for n in dict.fromkeys(_hash(x) for x in [alojamiento.nombre, *alojamiento.otros_nombres])
                   for ev in self._listar({P_TIPO: "reserva", P_ALOJAMIENTO: n})]
            grupos = self._agrupar(evs, [ev for ev in evs if _parte(ev) == "relevo"])
            self._estancias_leidas[clave] = [e for e in map(leer_estado, grupos) if e]
        estancias = self._estancias_leidas[clave]
        g = self._guardando
        if g and self.cfg.alojamiento_por_nombre(g["alojamiento"]) is alojamiento:
            estancias = [e for e in estancias if not reglas.misma_reserva(e, g)] + [g]
        return [e for e in estancias if e["checkin"] and e["checkout"] and not e["cancelada"]]

    def _desactualizado(self, ev: dict, parte: str, v: Vista, notas: Notas | None = None) -> bool:
        """¿Hay algo que escribir en el evento de esa parte (sin contar lo cambiado a mano)?"""
        cuerpo = self._cuerpo(ev, parte, _copia(v), notas)
        p_nuevas, p_ev = cuerpo["extendedProperties"]["private"], _props(ev)
        # La copia del que sale cuenta: si no, lo que el relevo no muestra (personas, peticiones...) se queda antiguo
        if any(p_ev.get(k) != val for k, val in p_nuevas.items() if not k.startswith(P_ESTADO)):
            return True
        actual, _ = self._leer_evento(ev)
        for k, val in cuerpo.items():
            if k in ("start", "end"):
                if actual["inicio" if k == "start" else "fin"] != _local(datetime.fromisoformat(val["dateTime"])):
                    return True
            elif k == "description":
                # Se compara el texto: Google puede guardar el HTML con otra forma (<br/>, atributos...) y no por eso
                # hay que reescribirlo en cada ejecución. Los de texto plano pasan a HTML una vez, por P_FORMATO
                if _texto_plano(ev.get(k) or "") != _texto_plano(val):
                    return True
            elif k != "extendedProperties" and (ev.get(k) or "") != val:
                return True
        return False

    def _poner_al_dia(self, eventos: dict, v: Vista, simulacion: bool = False,
                      forzar: bool = False, notas: dict[str, Notas] | None = None) -> None:
        """
        Reescribe las partes de la reserva que estén desactualizadas (todas, con `forzar`: ha llegado un correo y el
        estado guardado cambia aunque no se vea), crea las que falten, junta o separa el relevo y borra los duplicados.
        notas: cambios por hueco que pide otra reserva al juntar o separar su relevo.
        """
        cambios, absorbida = self._juntar_o_separar(eventos, v, simulacion)
        for hueco, n in (notas or {}).items():
            cambios[hueco] = cambios[hueco] + n if hueco in cambios else n
        for parte in _partes_de(v, eventos):
            hueco = PARTES[parte].hueco
            ev, n = eventos[hueco], cambios.get(hueco)
            if not forzar and ev is not None and not self._desactualizado(ev, parte, v, n):
                continue
            if simulacion:
                cuerpo = self._cuerpo(ev, parte, _copia(v), n)
                log.info("Se %s: %s", "crearía" if ev is None else "actualizaría",
                         cuerpo.get("summary") or ev.get("summary"))
                self.stats["creados" if ev is None else "limpiezas_recalculadas"] += 1
            else:
                self._escribir(eventos, parte, v, "actualizados" if forzar else "limpiezas_recalculadas", n)
        if absorbida and not simulacion:
            self.borrar_evento(absorbida)
            log.info("Salida eliminada (va en el relevo): %s", absorbida.get("summary"))
        if not simulacion:
            self._borrar_sobrantes(eventos)

    def _juntar_o_separar(self, eventos: dict, v: Vista, simulacion: bool) -> tuple[dict[str, Notas], dict | None]:
        """
        Junta en un relevo la salida de la reserva anterior y la entrada de esta, o lo separa si ya no lo es (cancelada,
        otras fechas). Solo lo hace la reserva que entra. Cada etiqueta llega a su nuevo evento antes de salir del
        anterior, así que si se corta a medias sigue en un evento donde es de la misma reserva, y la siguiente pasada
        termina el trabajo. Lo añadido al título va con las notas sin etiqueta, y un título del anfitrión, como una línea
        de notas. Por orden:
        1. Al separar, vuelve la salida del que salía (con su estado), con lo escrito en el relevo salvo las #entrada.
        2. Al juntar, las #salida de esta reserva que hay en su entrada pasan al relevo en el que sale o a su salida.
        3. Las #entrada de la salida del que sale ahora pasan a su entrada.
        Devuelve lo que falta, que hace _poner_al_dia: las notas de los eventos de esta reserva (por hueco; la salida se
        escribe antes que el relevo, que pierde las #salida y se queda con lo escrito en la salida del que sale) y esa
        salida, que se borra al final.
        """
        hueco = eventos["entrada"]
        _, manual = self._leer_evento(hueco)
        antes = _estado_guardado(hueco, P_SALIENTE) if _parte(hueco) == "relevo" else None
        ahora = v.sale if v.relevo else None
        sigue = bool(antes and ahora and reglas.misma_reserva(antes, ahora))
        notas: dict[str, Notas] = {}
        if antes and not sigue:
            self._contar("separados", "separaría" if simulacion else "separan", antes, v.e)
            sale = self.buscar_eventos_reserva(antes["codigo"], antes["alojamiento"], antes["checkin"], antes["checkout"])
            # Lo que escribió el anfitrión en el relevo cuenta, aunque ahora salga otro día
            self._poner_al_dia({**sale, "sale_en": None}, self._vista(leer_estado({**sale, "sale_en": hueco})), simulacion=simulacion,
                               notas={"salida": Notas(anadir=_sin_etiquetas(manual, DEL_QUE_ENTRA)) + _notas_del_titulo(hueco)})
        if hueco and not sigue and (antes or ahora):
            notas["entrada"] = Notas(quitar=DEL_QUE_SALE)
            if not antes and (lineas := _lineas_con(manual, DEL_QUE_SALE)):
                if eventos["sale_en"] and _sale_en(eventos["sale_en"], v.e):
                    self._anadir_notas(eventos["sale_en"], _sin_etiquetas(lineas, DEL_QUE_ENTRA), simulacion)
                else:
                    notas["salida"] = Notas(anadir=lineas)
        if not ahora:
            return notas, None
        if not sigue:
            self._contar("juntados", "juntaría" if simulacion else "juntan", ahora, v.e)
        # Ya juntados, sus eventos son los de su estado (los busca recalcular si le falta alguno): una salida que quede
        # (se cortó al borrarla) está ahí. Al juntarlos por primera vez se buscan todos
        sale = (v.eventos_sale if sigue and v.eventos_sale else
                self.buscar_eventos_reserva(ahora["codigo"], ahora["alojamiento"], ahora["checkin"], ahora["checkout"]))
        if not sale["salida"]:
            return notas, None
        _, manual_sale = self._leer_evento(sale["salida"])
        if (lineas := _lineas_con(manual_sale, DEL_QUE_ENTRA)) and not simulacion:
            self._poner_al_dia(sale, self._vista(leer_estado(sale)), notas={"entrada": Notas(anadir=lineas)})
            _, manual_sale = self._leer_evento(sale["salida"])      # su propio relevo puede haberle pasado sus #salida
        notas["entrada"] = (notas.get("entrada", Notas()) + Notas(anadir=_sin_etiquetas(manual_sale, DEL_QUE_ENTRA))
                            + _notas_del_titulo(sale["salida"]))
        return notas, sale["salida"]

    def _anadir_notas(self, ev: dict, lineas: str, simulacion: bool) -> None:
        """
        Añade líneas a lo que escribió el anfitrión en el relevo de la reserva siguiente, sin tocar nada más: son
        #salida de esta reserva, que también cuentan ahí, así que ni su estado ni lo que muestra cambian. (Su
        _poner_al_dia, en cambio, podría juntar a su vez y volver a escribir en esta reserva, que está a medias.)
        """
        actual, manual = self._leer_evento(ev)
        nuevo = Notas(anadir=lineas).aplicar(manual)
        if nuevo == manual:
            return
        self.stats["limpiezas_recalculadas"] += 1
        if simulacion:
            log.info("Se actualizaría: %s", ev.get("summary"))
            return
        self._vivo(self._pedir("PATCH", f"{self.url}/{ev['id']}", json={"description": _descripcion(nuevo, actual["auto"])}))
        log.info("Evento actualizado: %s", ev.get("summary"))

    def _contar(self, clave: str, verbo: str, sale: dict, entra: dict) -> None:
        self.stats[clave] += 1
        log.info("Se %s: %s %s · sale %s · entra %s", verbo, entra["alias"] or entra["alojamiento"],
                 formato.fecha_corta_es(entra["checkin"]), sale["codigo"] or "?", entra["codigo"] or "?")

    def borrar_evento(self, ev: dict) -> None:
        self._pedir("DELETE", f"{self.url}/{ev['id']}", ignorar=(404, 410))
        self._vivos.pop(ev["id"], None)

    def _reservas(self, alojamiento: str, campo: str, dia: date) -> list[tuple[dict, dict]]:
        """(eventos, estado) de las reservas del alojamiento que entran (campo 'checkin') o salen ('checkout') ese día."""
        filtros = {P_TIPO: "reserva", P_ALOJAMIENTO: _hash(alojamiento)}
        evs = self._listar({**filtros, P_CHECKIN if campo == "checkin" else P_CHECKOUT: dia.isoformat()})
        # Las que salen ese día pueden salir en un relevo: se lista una vez para todas
        relevos = self._listar({**filtros, P_CHECKIN: dia.isoformat(), P_PARTE: "relevo"}) if campo == "checkout" else None
        reservas = []
        for eventos in self._agrupar(evs, relevos):
            e = leer_estado(eventos)
            if e and e[campo] == dia.isoformat() and not _propios(eventos):
                # Solo está la copia del relevo: si aún tiene eventos, pueden decir otra fecha
                eventos = self.buscar_eventos_reserva(e["codigo"], e["alojamiento"], e["checkin"], e["checkout"])
                e = leer_estado(eventos)
            if e and e[campo] == dia.isoformat():
                reservas.append((eventos, e))
        return reservas

    def _reserva_anterior(self, estado: dict) -> tuple[dict, dict] | None:
        """(eventos, estado) de la reserva del mismo alojamiento que sale el día de entrada (o, si no hay, el día anterior)."""
        if not estado["alojamiento"]:
            return None
        d = date.fromisoformat(estado["checkin"])
        for dia in (d, d - timedelta(days=1)):
            if anterior := _anterior_en(self._reservas(estado["alojamiento"], "checkout", dia), estado, self.cfg):
                return anterior
        return None

    def _actualizar_siguientes(self, estado: dict, antes: dict | None = None) -> None:
        """Las reservas que entran el día de salida (o el siguiente) dependen de esta salida: se recalculan (y, si
        entran el mismo día, juntan o separan el relevo). Si la salida ha cambiado de día (`antes`, el estado guardado),
        también las de su día anterior: el relevo en el que salía se separa en esta misma pasada."""
        dias = {(e["alojamiento"], date.fromisoformat(e["checkout"]) + timedelta(days=n))
                for e in (estado, antes) if e and e["alojamiento"] and e["checkout"] for n in (0, 1)}
        for alojamiento, dia in sorted(dias):
            for eventos, sig in self._reservas(alojamiento, "checkin", dia):
                if reglas.misma_reserva(sig, estado):
                    continue
                self._poner_al_dia(eventos, self._vista(sig))

    # ------------------------------------------------------- tareas periódicas

    def recalcular_limpiezas(self, hoy: date, dias: int | None = 30, simulacion: bool = False) -> list[dict]:
        """
        Pone al día los eventos de las reservas en curso y de las que entran entre hoy y dentro de `dias`
        (None = todas), sin depender de que llegue un correo (cambios de fechas o de reglas, cancelaciones,
        eventos antiguos de toda la estancia, que pasan a
        entrada + salida, salidas y entradas del mismo día, que se juntan en un relevo).
        Devuelve los estados de las reservas que entran desde hoy con alerta de limpieza.
        """
        rango = {"timeMin": f"{hoy - timedelta(days=2)}T00:00:00Z"}
        if dias is not None:
            rango["timeMax"] = f"{hoy + timedelta(days=dias)}T00:00:00Z"
        reservas = []
        self._estancias_leidas = {}         # el locker compartido, con lo que haya ahora en el calendario
        evs = self._listar({P_TIPO: "reserva"}, **rango)
        for eventos in self._agrupar(evs, [ev for ev in evs if _parte(ev) == "relevo"]):
            e = leer_estado(eventos)
            if e and e["checkin"] and any(eventos[PARTES[p].hueco] is None for p in _partes_de(Vista(e), eventos)):
                # La otra parte puede quedar fuera del rango de fechas, y sus acuerdos cuentan: se busca aparte. Así
                # también el relevo en el que sale, que es del mismo día que su salida
                eventos = self.buscar_eventos_reserva(e["codigo"], e["alojamiento"], e["checkin"], e["checkout"])
                e = leer_estado(eventos)
            if e and e["checkin"]:
                reservas.append((eventos, e))
        # Por orden de entrada: al juntar o separar un relevo, la reserva que entra escribe en los eventos de la que
        # sale, que así ya se ha revisado y no los vuelve a escribir con lo que leyó antes
        reservas.sort(key=lambda r: r[1]["checkin"])
        alertas, dia = [], hoy.isoformat()
        self.stats["reservas_revisadas"] = 0
        for eventos, e in reservas:
            if (e["checkout"] or e["checkin"]) < dia or not e["alojamiento"]:
                continue
            self.stats["reservas_revisadas"] += 1
            if e["checkin"] >= dia:
                anterior = _anterior_en([r for r in reservas if _hash(r[1]["alojamiento"]) == _hash(e["alojamiento"])], e, self.cfg)
            else:
                # Estancia en curso: el huésped anterior puede quedar fuera del rango consultado
                anterior = self._reserva_anterior(e)
            v = Vista.de(e, anterior, self.cfg)
            self._poner_al_dia(eventos, v, simulacion)
            if v.limpieza and not v.limpieza["ok"] and e["checkin"] >= dia:
                alertas.append(e)
        self._estancias_leidas = {}         # lo que se lea después (otra pasada) vuelve al calendario
        return alertas

    def _propiedades(self, v: Vista, parte: str, limpieza: dict | None, anterior: dict | None) -> dict:
        estado = v.e
        p = {
            P_ORIGEN: ORIGEN,
            P_TIPO: "reserva",
            P_PARTE: parte,
            P_ALOJAMIENTO: _hash(estado["alojamiento"]),
            P_CHECKIN: estado["checkin"] or "",
            P_CHECKOUT: estado["checkout"] or "",
            P_LIMPIEZA: _huella(limpieza),
            P_FORMATO: FORMATO,
            **_trozos(P_ESTADO, estado, anterior),
            # Solo lo escribe la reserva que entra, cada vez que escribe el relevo; en otra parte, se borra
            **_trozos(P_SALIENTE, v.sale if parte == "relevo" else None, anterior),
        }
        if estado["codigo"]:
            p[P_CODIGO] = estado["codigo"]
        return p

    # -------------------------------------------------------------------- HTTP

    def _pedir(self, metodo: str, url: str, ignorar: tuple = (), **kw) -> dict:
        for espera in (*ESPERAS_S, None):
            try:
                resp = self.sesion.request(metodo, url, timeout=30, **kw)
            except OSError as e:          # los errores de red de requests heredan de OSError
                if espera is None:
                    raise
                log.warning("Google Calendar %s: %s — reintento en %ss", metodo, e, espera)
            else:
                if resp.status_code not in REINTENTABLES or espera is None:
                    break
                log.warning("Google Calendar %s → HTTP %s — reintento en %ss", metodo, resp.status_code, espera)
            self.dormir(espera)
        if resp.status_code in ignorar:
            return {}
        if resp.status_code >= 400:
            ayuda = ""
            if resp.status_code in (403, 404):
                ayuda = (" — ¿Has compartido el calendario con el email de la cuenta de servicio"
                         " («Hacer cambios en eventos») y es correcto [calendario] id?")
            if resp.status_code in (401, 403, 404) and metodo == "GET" and url == self.url:
                raise CalendarioInaccesible(f"Google Calendar no permite acceder al calendario (HTTP {resp.status_code})"
                                            f"{ayuda}")
            raise RuntimeError(f"Google Calendar {metodo} → HTTP {resp.status_code}: {resp.text[:300]}{ayuda}")
        return resp.json() if resp.content else {}


def leer_estado(eventos: dict) -> dict | None:
    """
    Estado JSON de la reserva: el del evento de entrada (si no, el de la salida, el de un duplicado o la copia del
    relevo en el que sale), con los horarios acordados por el anfitrión (#entrada / #salida) en sus eventos.
    """
    estado = _estado_propio(eventos) or _estado_guardado(eventos["sale_en"], P_SALIENTE)
    if estado is None:
        return None
    # Los acuerdos de horario los escribe el anfitrión en la descripción: lo que pone ahí manda (si borra la etiqueta,
    # el acuerdo desaparece). Cada evento cuenta solo sus etiquetas y, si dos dicen otra hora, manda el que la muestra
    fuentes = [(ev, PARTES[_parte(ev)].etiquetas) for ev in (eventos["entrada"], eventos["salida"]) if ev]
    if eventos["sale_en"]:
        fuentes.append((eventos["sale_en"], PARTES["relevo"].etiquetas_sale))
    horas = sorted((etiquetas.index(tipo), n, tipo, hora) for n, (ev, etiquetas) in enumerate(fuentes)
                   for tipo, hora in _acuerdos(ev).items() if hora and tipo in etiquetas)
    estado.update(acuerdo_entrada=None, acuerdo_salida=None)
    for *_, tipo, hora in horas:
        estado[f"acuerdo_{tipo}"] = estado[f"acuerdo_{tipo}"] or hora
    return estado


def en_calendario(eventos: dict) -> bool:
    """¿Tiene la reserva algún evento en el calendario (también el relevo en el que sale)?"""
    return any(eventos[k] for k in ("entrada", "salida", "sale_en"))


def _propios(eventos: dict) -> list[dict]:
    return [ev for ev in (eventos["entrada"], eventos["salida"], *eventos["sobrantes"]) if ev]


def _estado_propio(eventos: dict) -> dict | None:
    """El estado guardado en sus eventos: el de la entrada, si no el de la salida o el de un duplicado."""
    return next(filter(None, map(_estado_guardado, _propios(eventos))), None)


def _sale_en(relevo: dict, yo: dict) -> bool:
    """¿Es el relevo en el que sale la reserva `yo` (con su fecha de salida de ahora)?"""
    p = _props(relevo)
    return (p.get(P_PARTE) == "relevo" and p.get(P_ALOJAMIENTO) == _hash(yo["alojamiento"]) and p.get(P_CHECKIN) == yo["checkout"]
            and (sale := _estado_guardado(relevo, P_SALIENTE)) is not None and reglas.misma_reserva(sale, yo))


def _acuerdos(ev: dict) -> dict:
    """{'entrada': 'HH:MM' | None, 'salida': ...}. Solo de la parte del anfitrión (encima del separador): la automática
    sugiere '#entrada 12:30' y no es un acuerdo."""
    desc = _texto_plano(ev.get("description") or "").split(SEPARADOR, 1)[0]
    return {k.removeprefix("acuerdo_"): v for k, v in reglas.leer_acuerdos(desc).items()}


def _estado_guardado(ev: dict | None, prefijo: str = P_ESTADO) -> dict | None:
    p = _props(ev)
    n = int(p.get(f"{prefijo}n") or 0)
    if not n:
        return None
    try:
        return json.loads("".join(p.get(f"{prefijo}{i}") or "" for i in range(n)))
    except json.JSONDecodeError as e:
        log.warning("Estado ilegible en el evento %s: %s", ev.get("id"), e)
        return None


def _trozos(prefijo: str, estado: dict | None, anterior: dict | None) -> dict:
    """
    El estado en JSON, en trozos ({prefijo}n y {prefijo}0, 1...). PATCH fusiona las propiedades: los trozos que sobran
    de un estado anterior más largo (todos, sin estado) se borran con null.
    """
    datos = json.dumps(estado, ensure_ascii=False, separators=(",", ":")) if estado is not None else ""
    trozos = [datos[i:i + TAM_TROZO] for i in range(0, len(datos), TAM_TROZO)]
    n_anterior = int(_props(anterior).get(f"{prefijo}n") or 0)
    p = {f"{prefijo}{i}": t for i, t in enumerate(trozos)}
    p.update({f"{prefijo}{i}": None for i in range(len(trozos), n_anterior)})
    if trozos or n_anterior:
        p[f"{prefijo}n"] = str(len(trozos)) if trozos else None
    return p


def _parte(ev: dict | None) -> str:
    """Un evento sin parte es del formato anterior (uno por estancia) y hace de entrada."""
    return _props(ev).get(P_PARTE) or "entrada"


def _partes_de(v: Vista, eventos: dict) -> list[str]:
    """
    Las partes que debe tener la reserva: sin fecha de salida, o si sale ese día en el relevo de la siguiente, no tiene
    evento de salida. El relevo se escribe después de la salida: al juntarlos, las #salida de esta reserva pasan antes
    a su salida.
    """
    partes = ["salida", "relevo"] if v.relevo else ["entrada", "salida"]
    sale_en = eventos["sale_en"] and _sale_en(eventos["sale_en"], v.e)
    return [p for p in partes if v.e[PARTES[p].fecha] and not (p == "salida" and sale_en)]


def _anterior_en(candidatas: list[tuple[dict, dict]], estado: dict, cfg: Config) -> tuple[dict, dict] | None:
    """De las reservas candidatas (eventos, estado), la que sale el día de entrada de `estado` (o, si no hay, el día
    anterior)."""
    d = date.fromisoformat(estado["checkin"])
    for dia in (d, d - timedelta(days=1)):
        otras = [(eventos, e) for eventos, e in candidatas if e.get("checkout") == dia.isoformat()
                 and not e["cancelada"] and not reglas.misma_reserva(e, estado)]
        if otras:
            return max(otras, key=lambda r: reglas.hora_salida(r[1], cfg))
    return None


def _sin_huesped(estancias: list[dict], dia: str) -> bool:
    """¿No hay ningún huésped alojado ese día? El día de entrada o de salida, la llave está en el locker esa mañana. Un
    huésped que se va antes (reglas.sale_antes) ya no está desde ese día: su llave puede estar en el locker."""
    return not any(e["checkin"] < dia < (reglas.sale_antes(e) or e["checkout"]) for e in estancias)


def _dia_sin_huesped(estancias: list[dict], sale: dict) -> str | None:
    """El día en que limpieza deja la llave tras la reserva `sale` (el de salida o, si se va antes, ese) en que el otro
    alojamiento no tiene huésped, o None si lo tiene los dos días."""
    return next((d for d in dict.fromkeys(filter(None, (sale["checkout"], reglas.sale_antes(sale))))
                 if _sin_huesped(estancias, d)), None)


def _copia(v: Vista) -> Vista:
    """Para calcular sin tocar los estados (_preparar los completa)."""
    return replace(v, e=dict(v.e), sale=dict(v.sale) if v.sale else None)


def _descripcion(manual: str, auto: str | None) -> str:
    """
    Lo del anfitrión encima del separador y lo automático debajo (sin `auto`, la descripción es toda suya), en HTML
    (_html): lo que se lee de vuelta con _texto_plano es exactamente este texto.
    """
    if auto is None:
        return _html(manual)
    return _html((manual + "\n\n" if manual else "") + SEPARADOR + "\n" + auto)


# Una URL: hasta un espacio, una comilla o una etiqueta; sin la puntuación con la que acabe una frase
URL = re.compile(r"https?://[^\s<>\"]*[^\s<>\".,;:!?)\]]")


def _html(texto: str) -> str:
    """
    La descripción en HTML, con cada URL en un enlace (<a href>). Así las apps de Calendar no tienen que adivinar dónde
    acaba un link: en la de iPhone, el del locker salía cortado a mitad (15/12/2026) aunque el texto estaba entero.
    Líneas con <br> (sin \\n, que _texto_plano dejaría como otro salto) y la sangría con &nbsp; para que se vea.
    _texto_plano(_html(t)) == t para cualquier texto sin \\xa0 (lo pasa a espacio) ni \\r.
    """
    lineas = []
    for linea in texto.split("\n"):
        linea = html_escape(linea, quote=False)
        linea = URL.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', linea)
        sangria = len(linea) - len(linea.lstrip(" "))
        lineas.append("&nbsp;" * sangria + linea[sangria:])
    return "<br>".join(lineas)


def _sin_etiquetas(texto: str, tipo: str) -> str:
    """El texto sin las etiquetas #tipo (#entrada o #salida); una línea que solo tenía etiquetas desaparece."""
    lineas = []
    for l in texto.splitlines():
        sin = reglas.ETIQUETA_ACUERDO.sub(lambda m: "" if m.group(1).lower() == tipo else m.group(0), l)
        if sin == l:
            lineas.append(l)
        elif sin.strip():
            lineas.append(re.sub(r"\s{2,}", " ", sin).strip())
    return "\n".join(lineas).strip()


def _lineas_con(texto: str, tipo: str) -> str:
    """Las líneas con alguna etiqueta #tipo."""
    return "\n".join(l for l in texto.splitlines()
                     if any(m.group(1).lower() == tipo for m in reglas.ETIQUETA_ACUERDO.finditer(l)))


def _escrito(ev: dict | None) -> dict:
    try:
        return json.loads(_props(ev).get(P_ESCRITO) or "{}")
    except json.JSONDecodeError:
        return {}


def _mano_guardada(ev: dict | None) -> Mano:
    try:
        mano = json.loads(_props(ev).get(P_MANO) or "[]")
    except json.JSONDecodeError:
        return Mano()
    return Mano(*mano) if isinstance(mano, list) and len(mano) == 2 and all(isinstance(t, str) for t in mano) else Mano()


def _mano_titulo(ev: dict | None, auto: str | None = None) -> Mano | None:
    """
    Lo que el anfitrión ha añadido ahora al título automático, o None si lo ha cambiado (el título es suyo). El título
    automático de la última escritura es el trozo del título que, con lo añadido entonces, da la huella de lo escrito:
    no depende de config.toml ni del formato, y sirve también en los eventos de versiones que no guardaban lo añadido.
    Si no está pero sí `auto` (el título automático de ahora: el anfitrión lo puso al día a mano), lo añadido es lo de
    alrededor. Si están los dos, manda el de la última escritura: `auto` puede ser un trozo suyo (un acuerdo quitado).
    """
    guardada, previo = _mano_guardada(ev), _escrito(ev).get("summary")
    titulo = (ev or {}).get("summary") or ""
    if previo is None or _h(titulo) == previo:
        return guardada
    k = titulo.find(auto) if auto else -1
    fin = k + len(auto) if k >= 0 else 0
    trozos = ((i, j) for i in range(k + 1 if k >= 0 else len(titulo)) for j in range(len(titulo), max(i, fin - 1), -1)
              if not titulo[i].isspace() and not titulo[j - 1].isspace())
    hallada = next((Mano.alrededor(titulo, i, j) for i, j in trozos if _h(guardada.poner(titulo[i:j])) == previo), None)
    return Mano.alrededor(titulo, k, fin) if hallada is None and k >= 0 else hallada


def _notas_del_titulo(ev: dict) -> Notas:
    """Lo que escribió el anfitrión en el título, para otro evento: lo añadido o, si el título es suyo, una línea de notas."""
    mano = _mano_titulo(ev)
    return Notas(titulo=mano) if mano is not None else Notas(anadir=_linea_del_titulo(ev))


def _linea_del_titulo(ev: dict) -> str:
    """Un título del anfitrión como línea de notas: sin #entrada ni #salida, que en el título nunca fueron un acuerdo."""
    return _sin_etiquetas(_sin_etiquetas(ev.get("summary") or "", DEL_QUE_ENTRA), DEL_QUE_SALE)


def _juntar(a: str, b: str) -> str:
    """Dos trozos añadidos al título, `a` delante; si uno ya está en el otro, solo ese."""
    if a.strip() in b:
        return b
    if b.strip() in a:
        return a
    return a + ("" if a[-1].isspace() or b[0].isspace() else " ") + b


def _h(valor) -> str:
    """Huella de un valor; los textos se comparan sin espacios sobrantes al final de cada línea."""
    texto = "\n".join(l.rstrip() for l in str(valor if valor is not None else "").splitlines()).strip()
    return hashlib.sha1(texto.encode()).hexdigest()[:12]


def _texto_plano(desc: str) -> str:
    """Al editar la descripción en la web, Calendar la guarda en HTML: se pasa a texto para compararla."""
    if not re.search(r"<(br|p|div|span|b|i|u|a|ul|li)\b[^>]*>|&[a-z]+;|&#\d+;", desc, re.I):
        return desc
    t = re.sub(r"<br\s*/?>", "\n", desc, flags=re.I)
    t = re.sub(r"</(p|div|li)>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return unescape(t).replace("\xa0", " ")


def _local(d: datetime) -> str:
    """Hora local sin zona, 'yyyy-mm-ddTHH:MM'."""
    return d.strftime("%Y-%m-%dT%H:%M")


def _local_evento(campo: dict | None, tz: ZoneInfo) -> str | None:
    """'yyyy-mm-ddTHH:MM' en la zona del calendario, a partir de start/end de la API de Calendar."""
    t = (campo or {}).get("dateTime")
    if not t:
        return None
    d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return _local(d.astimezone(tz) if d.tzinfo else d)


def _terminado(ev: dict, hasta: date, tz: ZoneInfo) -> bool:
    """
    ¿Terminó antes del día `hasta`? Con marca cuenta la salida de la reserva, así una reserva que cruza ese día se
    conserva entera (también su entrada); sin marca, el final del evento.
    """
    p = _props(ev)
    if p.get(P_ORIGEN) == ORIGEN:
        return (p.get(P_CHECKOUT) or p.get(P_CHECKIN, "")) < hasta.isoformat()
    fin = ev.get("end") or {}
    # Un evento de día completo termina al empezar su end.date (que no se incluye)
    return (_local_evento(fin, tz) or fin.get("date", "") + "T00:00") <= f"{hasta}T00:00"


def _inicio(ev: dict) -> str:
    """Inicio tal como lo da la API: dateTime o, si es de día completo, date."""
    inicio = ev.get("start") or {}
    return inicio.get("dateTime") or inicio.get("date") or ""


def _huella(limpieza: dict | None) -> str:
    return json.dumps(limpieza, sort_keys=True, separators=(",", ":")) if limpieza else ""


def _props(ev: dict | None) -> dict:
    return ((ev or {}).get("extendedProperties") or {}).get("private") or {}


def _hash(nombre: str | None) -> str:
    return hashlib.sha1(clave_normalizada(nombre).encode()).hexdigest()[:16]
