from datetime import date, datetime, time, timedelta
import logging
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from apps.asistencia.models import HistorialHorasPracticas, RegistroAsistencia, SesionAsistencia
from apps.asistencia.serializers import AsistenciaHoyResponse, ResumenAsistenciaUsuario
from auditoria_helper import registrar_auditoria
from horario_models import HorarioBloque
from justificacion_models import Justificacion
from models import Usuario
from perfil_models import PerfilUsuario

TZ_PERU = ZoneInfo("America/Lima")

META_SEMANAL_BASE_HORAS = 40.0
META_SEMANAL_BASE_SEGUNDOS = int(META_SEMANAL_BASE_HORAS * 3600)
TOPE_SEMANAL_DEUDA_SEGUNDOS = META_SEMANAL_BASE_SEGUNDOS
GRACE_HEARTBEAT = timedelta(minutes=3)

def _segundos_computables_semana(segundos_trabajados: int) -> int:
    """Horas de una semana que cuentan para la deuda (máximo 40 h).

    Las horas extra se siguen mostrando en el tiempo trabajado y en el
    acumulado histórico, pero aquí se recortan: no compensan faltantes de
    esa semana ni reducen la meta de la semana siguiente.
    """
    return max(0, min(int(segundos_trabajados), TOPE_SEMANAL_DEUDA_SEGUNDOS))


def _deuda_semana_desde_segundos(segundos_trabajados: int) -> int:
    """Deuda de una semana ya finalizada, ignorando las horas extra."""
    return max(
        0,
        META_SEMANAL_BASE_SEGUNDOS
        - _segundos_computables_semana(segundos_trabajados),
    )


def _rango_fecha(fecha: date) -> tuple[datetime, datetime]:
    inicio = datetime.combine(fecha, time.min, tzinfo=TZ_PERU)
    fin = datetime.combine(fecha, time.max, tzinfo=TZ_PERU)
    return inicio, fin


def _normalizar_hora(hora: Optional[datetime]) -> Optional[datetime]:
    if hora is None:
        return None
    if hora.tzinfo is None:
        return hora.replace(tzinfo=TZ_PERU)
    return hora.astimezone(TZ_PERU)


def _registro_a_salida(registro: RegistroAsistencia) -> dict:
    return {
        "id": registro.id,
        "usuario_id": registro.usuario_id,
        "sesion_id": registro.sesion_id,
        "tipo": registro.tipo,
        "hora": _normalizar_hora(registro.hora),
        "notas": registro.notas,
    }


def obtener_registros_hoy(db: Session, usuario_id: int) -> List[RegistroAsistencia]:
    hoy = datetime.now(TZ_PERU).date()
    inicio, fin = _rango_fecha(hoy)
    return (
        db.query(RegistroAsistencia)
        .filter(
            RegistroAsistencia.usuario_id == usuario_id,
            RegistroAsistencia.hora >= inicio,
            RegistroAsistencia.hora <= fin,
        )
        .order_by(RegistroAsistencia.hora.asc(), RegistroAsistencia.id.asc())
        .all()
    )


def _obtener_registros_fecha(
    db: Session, usuario_id: int, fecha: date, bloquear: bool = False
) -> List[RegistroAsistencia]:
    inicio, fin = _rango_fecha(fecha)
    consulta = (
        db.query(RegistroAsistencia)
        .filter(
            RegistroAsistencia.usuario_id == usuario_id,
            RegistroAsistencia.hora >= inicio,
            RegistroAsistencia.hora <= fin,
        )
        .order_by(RegistroAsistencia.hora.asc(), RegistroAsistencia.id.asc())
    )
    if bloquear:
        consulta = consulta.with_for_update()
    return consulta.all()


def obtener_estado_asistencia(registros: List[RegistroAsistencia]) -> str:
    if not registros:
        return "SIN_ENTRADA"

    ultimo_tipo = registros[-1].tipo
    if ultimo_tipo in ("ENTRADA", "BREAK_FIN"):
        return "TRABAJANDO"
    if ultimo_tipo == "BREAK_INICIO":
        return "EN_BREAK"
    if ultimo_tipo == "SALIDA":
        return "FINALIZADO"
    return "SIN_ENTRADA"


def _ultimo_registro_reciente(
    db: Session, usuario_id: int, ahora: datetime, bloquear: bool = False
) -> Optional[RegistroAsistencia]:
    desde = ahora - timedelta(hours=24)
    consulta = (
        db.query(RegistroAsistencia)
        .filter(
            RegistroAsistencia.usuario_id == usuario_id,
            RegistroAsistencia.hora >= desde,
            RegistroAsistencia.hora <= ahora,
        )
        .order_by(RegistroAsistencia.hora.desc(), RegistroAsistencia.id.desc())
    )
    if bloquear:
        consulta = consulta.with_for_update()
    return consulta.first()


def _estado_actual_usuario(
    db: Session, usuario_id: int, ahora: datetime, bloquear: bool = False
) -> tuple[List[RegistroAsistencia], str]:
    registros = _obtener_registros_fecha(db, usuario_id, ahora.date(), bloquear=bloquear)
    if registros:
        return registros, obtener_estado_asistencia(registros)
    ultimo = _ultimo_registro_reciente(db, usuario_id, ahora, bloquear=bloquear)
    if ultimo is not None and ultimo.tipo in ("ENTRADA", "BREAK_INICIO", "BREAK_FIN"):
        return [ultimo], obtener_estado_asistencia([ultimo])
    return [], "SIN_ENTRADA"


def _crear_registro(
    db: Session,
    usuario: Usuario,
    tipo: str,
    notas: Optional[str],
    request: Request,
) -> dict:
    usuario_bloqueado = (
        db.query(Usuario)
        .filter(Usuario.id == usuario.id)
        .with_for_update()
        .first()
    )
    if usuario_bloqueado is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    ahora = datetime.now(TZ_PERU)
    registros, estado = _estado_actual_usuario(db, usuario.id, ahora, bloquear=True)
    ultima_entrada_idx = max(
        (i for i, r in enumerate(registros) if r.tipo == "ENTRADA"),
        default=-1,
    )
    bloque_actual = registros[ultima_entrada_idx:] if ultima_entrada_idx >= 0 else []

    if tipo == "ENTRADA":
        if estado not in ("SIN_ENTRADA", "FINALIZADO"):
            raise HTTPException(
                status_code=400,
                detail="Debes registrar tu salida antes de iniciar una nueva entrada",
            )
    elif tipo == "BREAK_INICIO":
        if estado != "TRABAJANDO":
            raise HTTPException(
                status_code=400,
                detail="Solo puedes iniciar un descanso mientras estás trabajando",
            )
        if any(r.tipo == "BREAK_INICIO" for r in bloque_actual):
            raise HTTPException(
                status_code=400,
                detail="Ya registraste un descanso en este bloque",
            )
    elif tipo == "BREAK_FIN":
        if estado != "EN_BREAK":
            raise HTTPException(
                status_code=400,
                detail="No tienes un descanso activo",
            )
    elif tipo == "SALIDA":
        if estado == "EN_BREAK":
            raise HTTPException(
                status_code=400,
                detail="Debes terminar tu descanso antes de registrar la salida",
            )
        if estado != "TRABAJANDO":
            raise HTTPException(
                status_code=400,
                detail="Solo puedes registrar salida mientras estás trabajando",
            )

    registro = RegistroAsistencia(
        usuario_id=usuario.id,
        tipo=tipo,
        hora=ahora,
        ip_address=request.client.host if request.client else None,
        notas=notas,
    )
    db.add(registro)
    db.flush()

    if tipo == "SALIDA":
        sesion_activa = (
            db.query(SesionAsistencia)
            .filter(
                SesionAsistencia.usuario_id == usuario.id,
                SesionAsistencia.estado == "ACTIVA",
            )
            .with_for_update()
            .first()
        )
        if sesion_activa is not None:
            sesion_activa.estado = "CERRADA"
            sesion_activa.fin_en = ahora

    registrar_auditoria(
        db=db,
        usuario=usuario,
        accion="ASISTENCIA",
        entidad="ASISTENCIA",
        entidad_id=registro.id,
        entidad_nombre=f"{usuario.nombre} {usuario.apellido}",
        detalle=f"Registró {tipo} a las {ahora.isoformat()}",
    )
    respuesta = _registro_a_salida(registro)
    db.commit()
    return respuesta


def _fecha_hoy() -> date:
    return datetime.now(TZ_PERU).date()


def _horas_horario_fecha(
    db: Session, usuario_id: int, fecha: date
) -> tuple[float, Optional[int]]:
    bloques = (
        db.query(HorarioBloque)
        .filter(
            HorarioBloque.usuario_id == usuario_id,
            HorarioBloque.dia_semana == fecha.isoweekday(),
        )
        .all()
    )
    if not bloques:
        return 8.0, None
    hora_inicio = min(bloque.hora_inicio for bloque in bloques)
    horas_distintas = len({
        bloque.hora_inicio for bloque in bloques
    })
    return float(horas_distintas), hora_inicio


def _horas_horario_semana(db: Session, usuario_id: int, lunes: date) -> float:
    horas_totales = 0.0
    for dia in range(7):
        fecha = lunes + timedelta(days=dia)
        horas_totales += _horas_horario_fecha(db, usuario_id, fecha)[0]
    return horas_totales if horas_totales else 40.0


def _meta_semanal_base(db: Session, usuario_id: int, lunes: date) -> float:
    return META_SEMANAL_BASE_HORAS


def _deuda_horas_semanas_finalizadas(
    db: Session,
    usuario_id: int,
    lunes_actual: date,
) -> int:
    lunes_semana_anterior = lunes_actual - timedelta(days=7)
    domingo_semana_anterior = lunes_semana_anterior + timedelta(days=6)

    fechas_usuario = (
        db.query(
            Usuario.fecha_inicio_rastreo,
            Usuario.fecha_inicio_practicas,
        )
        .filter(Usuario.id == usuario_id)
        .first()
    )
    fecha_inicio_rastreo, fecha_inicio_practicas = (
        fechas_usuario if fechas_usuario is not None else (None, None)
    )

    if fecha_inicio_rastreo is not None:
        if lunes_semana_anterior < fecha_inicio_rastreo:
            return 0
        corte = fecha_inicio_rastreo
    elif fecha_inicio_practicas is not None:
        if lunes_semana_anterior < fecha_inicio_practicas:
            return 0
        corte = fecha_inicio_practicas
    else:
        primer_registro = (
            db.query(RegistroAsistencia)
            .filter(RegistroAsistencia.usuario_id == usuario_id)
            .order_by(RegistroAsistencia.hora.asc())
            .first()
        )
        if primer_registro is None:
            return 0

        fecha_primer_registro = _normalizar_hora(primer_registro.hora).date()
        if fecha_primer_registro > domingo_semana_anterior:
            return 0
        corte = None

    segundos_trabajados = 0
    for dia in range(7):
        fecha_dia = lunes_semana_anterior + timedelta(days=dia)
        if corte is not None and fecha_dia < corte:
            continue
        efectivo, _, _ = _tiempo_efectivo_dia(
            _registros_fecha(db, usuario_id, fecha_dia),
            datetime.combine(fecha_dia, time.max, tzinfo=TZ_PERU),
        )
        segundos_trabajados += efectivo

    return _deuda_semana_desde_segundos(segundos_trabajados)


def _registros_fecha(db: Session, usuario_id: int, fecha: date) -> list[RegistroAsistencia]:
    return _obtener_registros_fecha(db, usuario_id, fecha)


def _tiempo_efectivo_dia(
    registros: List[RegistroAsistencia],
    ahora: datetime,
) -> tuple[int, int, int]:
    entrada_actual: Optional[datetime] = None
    break_inicio: Optional[datetime] = None
    segundos_trabajados = 0
    segundos_break = 0

    for registro in registros:
        momento = _normalizar_hora(registro.hora)
        if momento is None:
            continue
        if registro.tipo == "ENTRADA":
            if entrada_actual is None:
                entrada_actual = momento
        elif registro.tipo == "BREAK_INICIO":
            if entrada_actual is not None and break_inicio is None:
                break_inicio = momento
        elif registro.tipo == "BREAK_FIN":
            if break_inicio is not None and momento >= break_inicio:
                segundos_break += int((momento - break_inicio).total_seconds())
            break_inicio = None
        elif registro.tipo == "SALIDA":
            if entrada_actual is not None and momento >= entrada_actual:
                if break_inicio is not None and momento >= break_inicio:
                    segundos_break += int((momento - break_inicio).total_seconds())
                    break_inicio = None
                segundos_trabajados += int((momento - entrada_actual).total_seconds())
            entrada_actual = None
            break_inicio = None

    if entrada_actual is not None and ahora >= entrada_actual:
        if break_inicio is not None and ahora >= break_inicio:
            segundos_break += int((ahora - break_inicio).total_seconds())
        segundos_trabajados += int((ahora - entrada_actual).total_seconds())

    return segundos_trabajados, segundos_break, segundos_trabajados


def _respuesta_personal(
    db: Session, usuario_id: int, fecha: date
) -> AsistenciaHoyResponse:
    registros = _obtener_registros_fecha(db, usuario_id, fecha)
    justificacion_falta = (
        db.query(Justificacion)
        .filter(
            Justificacion.usuario_id == usuario_id,
            Justificacion.fecha == fecha,
            Justificacion.tipo == "Falta",
            Justificacion.estado == "ACEPTADA",
        )
        .order_by(
            Justificacion.intento_numero.desc(),
            Justificacion.fecha_resolucion.desc(),
            Justificacion.id.desc(),
        )
        .first()
    )

    estado = obtener_estado_asistencia(registros)
    if not registros and fecha == _fecha_hoy():
        _, estado = _estado_actual_usuario(db, usuario_id, ahora_peru(), bloquear=False)
    if justificacion_falta is not None:
        estado = "FALTA_JUSTIFICADA"

    return AsistenciaHoyResponse(
        usuario_id=usuario_id,
        fecha=fecha.isoformat(),
        registros=[_registro_a_salida(registro) for registro in registros],
        estado=estado,
        justificacion_falta=(
            {
                "asunto": justificacion_falta.asunto,
                "mensaje": justificacion_falta.mensaje,
            }
            if justificacion_falta is not None
            else None
        ),
    )


def _resumen_usuarios(
    db: Session, fecha: date
) -> List[ResumenAsistenciaUsuario]:
    _, fin = _rango_fecha(fecha)
    ahora = datetime.now(TZ_PERU)
    fecha_hoy = _fecha_hoy()
    usuarios_con_perfil = (
        db.query(Usuario, PerfilUsuario)
        .outerjoin(PerfilUsuario, PerfilUsuario.usuario_id == Usuario.id)
        .order_by(Usuario.id.asc())
        .all()
    )
    registros = (
        db.query(RegistroAsistencia)
        .filter(RegistroAsistencia.hora <= fin)
        .order_by(
            RegistroAsistencia.usuario_id.asc(),
            RegistroAsistencia.hora.asc(),
            RegistroAsistencia.id.asc(),
        )
        .all()
    )

    registros_por_usuario: dict[
        int, dict[date, List[RegistroAsistencia]]
    ] = {}
    for registro in registros:
        fecha_registro = _normalizar_hora(registro.hora).date()
        registros_por_usuario.setdefault(registro.usuario_id, {}).setdefault(
            fecha_registro, []
        ).append(registro)

    justificaciones_aceptadas = (
        db.query(Justificacion)
        .filter(
            Justificacion.fecha == fecha,
            Justificacion.estado == "ACEPTADA",
        )
        .all()
    )
    por_usuario_justificacion = {
        justificacion.usuario_id: justificacion
        for justificacion in justificaciones_aceptadas
    }

    resumen = []
    for usuario, perfil in usuarios_con_perfil:
        dias_registrados = registros_por_usuario.get(usuario.id, {})
        eventos = dias_registrados.get(fecha, [])
        justificacion = por_usuario_justificacion.get(usuario.id)
        horas = {evento.tipo: _normalizar_hora(evento.hora) for evento in eventos}
        inicio_break = horas.get("BREAK_INICIO")
        fin_break = horas.get("BREAK_FIN")
        duracion_break = None
        if inicio_break is not None and fin_break is not None:
            duracion_break = int((fin_break - inicio_break).total_seconds())
        avatar_url = perfil.avatar_url if perfil else None
        corte_acumulado = (
            usuario.fecha_inicio_rastreo
            if usuario.fecha_inicio_rastreo is not None
            else usuario.fecha_inicio_practicas
        )
        segundos_acumulados = 0
        for fecha_registro, eventos_dia in dias_registrados.items():
            if (
                corte_acumulado is not None
                and fecha_registro < corte_acumulado
            ):
                continue
            fin_jornada = (
                ahora
                if fecha_registro == fecha and fecha == fecha_hoy
                else datetime.combine(
                    fecha_registro, time.max, tzinfo=TZ_PERU
                )
            )
            segundos_dia, _, _ = _tiempo_efectivo_dia(
                eventos_dia,
                fin_jornada,
            )
            segundos_acumulados += segundos_dia

        resumen.append(
            ResumenAsistenciaUsuario(
                usuario_id=usuario.id,
                usuario_nombre=f"{usuario.nombre} {usuario.apellido}".strip(),
                usuario_email=usuario.email,
                rol=usuario.rol or "",
                horas_acumuladas=segundos_acumulados / 3600,
                fecha_inicio_practicas=usuario.fecha_inicio_practicas,
                fecha_inicio_rastreo=usuario.fecha_inicio_rastreo,
                avatar_url=avatar_url,
                entrada=horas.get("ENTRADA"),
                break_inicio=inicio_break,
                break_fin=fin_break,
                salida=horas.get("SALIDA"),
                duracion_break_segundos=duracion_break,
                estado=obtener_estado_asistencia(eventos),
                tiene_entrada="ENTRADA" in horas,
                justificacion_aceptada=justificacion is not None,
                comentario_admin=(
                    justificacion.comentario_admin if justificacion else None
                ),
                justificacion_asunto=(
                    justificacion.asunto if justificacion else None
                ),
                justificacion_mensaje=(
                    justificacion.mensaje if justificacion else None
                ),
                justificacion_evidencia_url=(
                    justificacion.evidencia_url if justificacion else None
                ),
            )
        )
    return resumen



def ahora_peru() -> datetime:
    return datetime.now(TZ_PERU)


def iniciar_bloque_service(db: Session, usuario: Usuario, request: Request, notas: Optional[str]):
    ahora = ahora_peru()
    usuario_bloqueado = (
        db.query(Usuario)
        .filter(Usuario.id == usuario.id)
        .with_for_update()
        .first()
    )
    if usuario_bloqueado is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    sesion_activa = (
        db.query(SesionAsistencia)
        .filter(
            SesionAsistencia.usuario_id == usuario.id,
            SesionAsistencia.estado == "ACTIVA",
        )
        .with_for_update()
        .first()
    )
    if sesion_activa:
        return {"sesion_id": sesion_activa.sesion_id, "estado": sesion_activa.estado}

    _, estado = _estado_actual_usuario(db, usuario.id, ahora, bloquear=True)

    import uuid
    sesion_id = str(uuid.uuid4())
    sesion = SesionAsistencia(
        sesion_id=sesion_id,
        usuario_id=usuario.id,
        estado="ACTIVA",
        inicio_en=ahora,
        ultimo_heartbeat=ahora,
    )
    db.add(sesion)

    if estado in ("SIN_ENTRADA", "FINALIZADO"):
        db.add(
            RegistroAsistencia(
                usuario_id=usuario.id,
                sesion_id=sesion_id,
                tipo="ENTRADA",
                hora=ahora,
                ip_address=request.client.host if request.client else None,
                notas=notas,
            )
        )
    elif estado in ("TRABAJANDO", "EN_BREAK"):
        pass
    else:
        raise HTTPException(status_code=400, detail="No puedes iniciar un bloque en este estado")

    db.commit()
    return {"sesion_id": sesion_id, "estado": "ACTIVA"}


def heartbeat_service(db: Session, usuario: Usuario, request: Request, sesion_id: str):
    sesion_id_limpio = (sesion_id or "").strip()
    if not sesion_id_limpio:
        raise HTTPException(status_code=400, detail="sesion_id inválido")

    ahora = ahora_peru()
    sesion = (
        db.query(SesionAsistencia)
        .filter(
            SesionAsistencia.sesion_id == sesion_id_limpio,
            SesionAsistencia.usuario_id == usuario.id,
        )
        .with_for_update()
        .first()
    )
    if sesion is None:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")

    if sesion.estado != "ACTIVA":
        return {
            "sesion_id": sesion.sesion_id,
            "estado": sesion.estado,
            "ultimo_heartbeat": sesion.ultimo_heartbeat,
            "fin_en": sesion.fin_en,
        }

    ultimo = _normalizar_hora(sesion.ultimo_heartbeat) if sesion.ultimo_heartbeat is not None else None
    if ultimo is not None and (ahora - ultimo) > GRACE_HEARTBEAT:
        sesion.estado = "CERRADA"
        sesion.fin_en = ultimo
        db.add(
            RegistroAsistencia(
                usuario_id=usuario.id,
                sesion_id=sesion.sesion_id,
                tipo="SALIDA",
                hora=ultimo,
                ip_address=request.client.host if request.client else None,
                notas="Cierre automático por falta de heartbeat",
            )
        )
        db.commit()
        return {
            "sesion_id": sesion.sesion_id,
            "estado": "CERRADA",
            "ultimo_heartbeat": sesion.ultimo_heartbeat,
            "fin_en": sesion.fin_en,
        }

    sesion.ultimo_heartbeat = ahora
    db.commit()
    db.refresh(sesion)
    return {
        "sesion_id": sesion.sesion_id,
        "estado": sesion.estado,
        "ultimo_heartbeat": sesion.ultimo_heartbeat,
        "fin_en": sesion.fin_en,
    }


def cerrar_sesiones_vencidas(db: Session) -> int:
    ahora = ahora_peru()
    limite = ahora - GRACE_HEARTBEAT
    sesiones = (
        db.query(SesionAsistencia)
        .filter(SesionAsistencia.estado == "ACTIVA")
        .all()
    )
    cerradas = 0
    for sesion in sesiones:
        ultimo = sesion.ultimo_heartbeat
        if ultimo is None:
            continue
        ultimo = _normalizar_hora(ultimo)
        if ultimo > limite:
            continue
        sesion_activa = (
            db.query(SesionAsistencia)
            .filter(
                SesionAsistencia.id == sesion.id,
                SesionAsistencia.estado == "ACTIVA",
            )
            .with_for_update()
            .first()
        )
        if sesion_activa is None:
            continue
        ultimo = _normalizar_hora(sesion_activa.ultimo_heartbeat)
        sesion_activa.estado = "CERRADA"
        sesion_activa.fin_en = ultimo
        db.add(
            RegistroAsistencia(
                usuario_id=sesion_activa.usuario_id,
                sesion_id=sesion_activa.sesion_id,
                tipo="SALIDA",
                hora=ultimo,
                ip_address=None,
                notas="Cierre automático por falta de heartbeat",
            )
        )
        cerradas += 1
        db.commit()
    return cerradas
