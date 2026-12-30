from datetime import date, datetime, time, timedelta
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from apps.asistencia.serializers import (
    AsistenciaHoyResponse,
    BloqueIniciarRequest,
    BloqueIniciarResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    HistorialManualCrear,
    HistorialManualOut,
    RegistroAsistenciaCrear,
    RegistroAsistenciaOut,
    ResumenAsistenciaUsuario,
)
from apps.asistencia.services import (
    TZ_PERU,
    _crear_registro,
    _deuda_horas_semanas_finalizadas,
    _fecha_hoy,
    _horas_horario_fecha,
    _meta_semanal_base,
    _normalizar_hora,
    _registros_fecha,
    _respuesta_personal,
    _resumen_usuarios,
    _tiempo_efectivo_dia,
    heartbeat_service,
    iniciar_bloque_service,
    obtener_estado_asistencia,
)
from database import get_db
from models import Usuario
from security import get_usuario_actual, requiere_admin
from apps.asistencia.models import HistorialHorasPracticas

router = APIRouter(prefix="/asistencia", tags=["Asistencia"])

@router.get("/resumen-horas")
def resumen_horas(
    fecha: Optional[date] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    hoy = fecha or _fecha_hoy()
    ahora = datetime.now(TZ_PERU)
    fecha_fin_semana = hoy
    lunes = hoy - timedelta(days=hoy.weekday())

    registros_hoy = _registros_fecha(db, usuario.id, hoy)
    horas_objetivo, hora_inicio = _horas_horario_fecha(db, usuario.id, hoy)
    segundos_objetivo = int(horas_objetivo * 3600)

    trabajando, en_break, presencia = _tiempo_efectivo_dia(
        registros_hoy,
        ahora if hoy == _fecha_hoy() else datetime.combine(
            hoy, time.max, tzinfo=TZ_PERU
        ),
    )
    pendiente = max(0, segundos_objetivo - trabajando)
    entrada = next(
        (
            _normalizar_hora(registro.hora)
            for registro in registros_hoy
            if registro.tipo == "ENTRADA"
        ),
        None,
    )
    estado_dia = "SIN_ENTRADA"
    if entrada is not None:
        estado_dia = obtener_estado_asistencia(registros_hoy)

    tardanza = False
    minutos_tardanza = 0
    if entrada is not None and hora_inicio is not None and 0 <= hora_inicio <= 23:
        inicio_programado = datetime.combine(
            hoy,
            time(hour=hora_inicio),
            tzinfo=TZ_PERU,
        )
        minutos_tardanza = max(
            0,
            int((entrada - inicio_programado).total_seconds() // 60),
        )
        tardanza = entrada > inicio_programado + timedelta(minutes=30)

    inicio_semana = lunes
    registros_semana = []
    for dia in range(7):
        fecha_dia = inicio_semana + timedelta(days=dia)
        if fecha_dia > fecha_fin_semana:
            break
        registros_semana.extend(_registros_fecha(db, usuario.id, fecha_dia))

    corte_semana = usuario.fecha_inicio_rastreo
    segundos_semana = 0
    for dia in range((fecha_fin_semana - lunes).days + 1):
        fecha_dia = lunes + timedelta(days=dia)
        if corte_semana is not None and fecha_dia < corte_semana:
            continue
        efectivo, _, _ = _tiempo_efectivo_dia(
            _registros_fecha(db, usuario.id, fecha_dia),
            ahora if fecha_dia == _fecha_hoy() else datetime.combine(
                fecha_dia, time.max, tzinfo=TZ_PERU
            ),
        )
        segundos_semana += efectivo

    meta_base = _meta_semanal_base(db, usuario.id, lunes)
    segundos_deuda = _deuda_horas_semanas_finalizadas(db, usuario.id, lunes)
    meta_ajustada = meta_base + (segundos_deuda / 3600)
    mensaje_deuda = None
    if segundos_deuda > 0:
        horas_deuda = segundos_deuda / 3600
        mensaje_deuda = (
            f"Tienes {horas_deuda:g} horas pendientes de semanas anteriores. "
            f"Meta ajustada: {meta_ajustada:g}h"
        )

    tarde_semana = 0
    for dia in range((hoy - lunes).days + 1):
        fecha_dia = lunes + timedelta(days=dia)
        registros_dia = _registros_fecha(db, usuario.id, fecha_dia)
        entrada_dia = next(
            (
                _normalizar_hora(registro.hora)
                for registro in registros_dia
                if registro.tipo == "ENTRADA"
            ),
            None,
        )
        _, hora_inicio_dia = _horas_horario_fecha(db, usuario.id, fecha_dia)
        if entrada_dia is not None and hora_inicio_dia is not None and 0 <= hora_inicio_dia <= 23:
            inicio_dia = datetime.combine(
                fecha_dia,
                time(hour=hora_inicio_dia),
                tzinfo=TZ_PERU,
            )
            if entrada_dia > inicio_dia + timedelta(minutes=30):
                tarde_semana += 1

    historial = (
        db.query(HistorialHorasPracticas)
        .filter(HistorialHorasPracticas.usuario_id == usuario.id)
        .first()
    )
    horas_historial = float(historial.horas_acumuladas) if historial else 0.0

    return {
        "usuario_id": usuario.id,
        "fecha": hoy.isoformat(),
        "diario": {
            "horas_objetivo": horas_objetivo,
            "segundos_objetivo": segundos_objetivo,
            "trabajando_segundos": trabajando,
            "en_break_segundos": en_break,
            "pendiente_segundos": pendiente,
            "presencia_segundos": presencia,
            "estado": estado_dia,
        },
        "tardanza": {
            "aplica": tardanza,
            "minutos_desde_inicio": minutos_tardanza,
            "tolerancia_minutos": 30,
            "cantidad_semana": tarde_semana,
        },
        "semanal": {
            "meta_base_horas": meta_base,
            "meta_ajustada_horas": meta_ajustada,
            "trabajadas_segundos": segundos_semana,
            "pendiente_segundos": max(
                0,
                int(meta_ajustada * 3600) - segundos_semana,
            ),
            "horas_deuda_semana_anterior": segundos_deuda / 3600,
            "mensaje_deuda": mensaje_deuda,
            "semana_inicio": lunes.isoformat(),
            "semana_fin": (lunes + timedelta(days=6)).isoformat(),
        },
        "historial_practicas": {
            "horas_acumuladas": horas_historial,
        },
    }



@router.post("/historial-manual", response_model=HistorialManualOut)
def registrar_historial_manual(
    datos: HistorialManualCrear,
    db: Session = Depends(get_db),
    _: Usuario = Depends(requiere_admin),
):
    usuario = db.query(Usuario).filter(Usuario.id == datos.usuario_id).first()
    if usuario is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    historial = (
        db.query(HistorialHorasPracticas)
        .filter(HistorialHorasPracticas.usuario_id == datos.usuario_id)
        .first()
    )
    if historial is None:
        historial = HistorialHorasPracticas(usuario_id=datos.usuario_id)
        db.add(historial)

    historial.horas_acumuladas = datos.horas_acumuladas
    db.commit()
    db.refresh(historial)
    return HistorialManualOut(
        usuario_id=historial.usuario_id,
        horas_acumuladas=float(historial.horas_acumuladas),
        actualizado_en=_normalizar_hora(historial.actualizado_en),
    )


@router.post("/entrada", response_model=RegistroAsistenciaOut)
def registrar_entrada(
    request: Request,
    datos: Optional[RegistroAsistenciaCrear] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    return _crear_registro(
        db, usuario, "ENTRADA", datos.notas if datos else None, request
    )



@router.post("/break/iniciar", response_model=RegistroAsistenciaOut)
def iniciar_break(
    request: Request,
    datos: Optional[RegistroAsistenciaCrear] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    return _crear_registro(
        db, usuario, "BREAK_INICIO", datos.notas if datos else None, request
    )



@router.post("/break/terminar", response_model=RegistroAsistenciaOut)
def terminar_break(
    request: Request,
    datos: Optional[RegistroAsistenciaCrear] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    return _crear_registro(
        db, usuario, "BREAK_FIN", datos.notas if datos else None, request
    )



@router.post("/salida", response_model=RegistroAsistenciaOut)
def registrar_salida(
    request: Request,
    datos: Optional[RegistroAsistenciaCrear] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    return _crear_registro(
        db, usuario, "SALIDA", datos.notas if datos else None, request
    )



@router.get("/hoy", response_model=AsistenciaHoyResponse)
def asistencia_hoy(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    try:
        return _respuesta_personal(db, usuario.id, _fecha_hoy())
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        logger.exception(
            "Error de base de datos en GET /asistencia/hoy",
            extra={"usuario_id": usuario.id, "endpoint": "/asistencia/hoy"},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar la asistencia de hoy.",
        )
    except Exception:
        logger.exception(
            "Error inesperado en GET /asistencia/hoy",
            extra={"usuario_id": usuario.id, "endpoint": "/asistencia/hoy"},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar la asistencia de hoy.",
        )



@router.get("/por-fecha", response_model=AsistenciaHoyResponse)
def asistencia_por_fecha(
    fecha: date,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    try:
        return _respuesta_personal(db, usuario.id, fecha)
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        logger.exception(
            "Error de base de datos en GET /asistencia/por-fecha",
            extra={"usuario_id": usuario.id, "fecha": fecha.isoformat()},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar la asistencia por fecha.",
        )
    except Exception:
        logger.exception(
            "Error inesperado en GET /asistencia/por-fecha",
            extra={"usuario_id": usuario.id, "fecha": fecha.isoformat()},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar la asistencia por fecha.",
        )



@router.get("/admin/hoy", response_model=List[ResumenAsistenciaUsuario])
def asistencia_admin_hoy(
    db: Session = Depends(get_db),
    _: Usuario = Depends(requiere_admin),
):
    try:
        return _resumen_usuarios(db, _fecha_hoy())
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error inesperado en GET /asistencia/admin/hoy")
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar el resumen de asistencia.",
        )



@router.get("/admin/por-fecha", response_model=List[ResumenAsistenciaUsuario])
def asistencia_admin_por_fecha(
    fecha: date,
    db: Session = Depends(get_db),
    _: Usuario = Depends(requiere_admin),
):
    try:
        return _resumen_usuarios(db, fecha)
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Error inesperado en GET /asistencia/admin/por-fecha",
            extra={"fecha": fecha.isoformat()},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al consultar el resumen de asistencia.",
        )


@router.post("/bloque/iniciar", response_model=BloqueIniciarResponse)
def iniciar_bloque(
    request: Request,
    datos: BloqueIniciarRequest | None = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    try:
        return iniciar_bloque_service(db, usuario, request, datos.notas if datos else None)
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        logger.exception(
            "Error de base de datos en POST /asistencia/bloque/iniciar",
            extra={"usuario_id": usuario.id},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al iniciar el bloque de asistencia.",
        )
    except Exception:
        db.rollback()
        logger.exception(
            "Error inesperado en POST /asistencia/bloque/iniciar",
            extra={"usuario_id": usuario.id},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al iniciar el bloque de asistencia.",
        )


@router.post("/bloque/heartbeat", response_model=HeartbeatResponse)
def heartbeat_bloque(
    datos: HeartbeatRequest,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_usuario_actual),
):
    try:
        return heartbeat_service(db, usuario, request, datos.sesion_id)
    except HTTPException:
        raise
    except SQLAlchemyError:
        db.rollback()
        logger.exception(
            "Error de base de datos en POST /asistencia/bloque/heartbeat",
            extra={"usuario_id": usuario.id, "sesion_id": datos.sesion_id},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al procesar el heartbeat.",
        )
    except Exception:
        db.rollback()
        logger.exception(
            "Error inesperado en POST /asistencia/bloque/heartbeat",
            extra={"usuario_id": usuario.id, "sesion_id": datos.sesion_id},
        )
        raise HTTPException(
            status_code=500,
            detail="Error interno al procesar el heartbeat.",
        )

