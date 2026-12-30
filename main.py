import asyncio
import os

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from apps.asistencia.urls import router as asistencia_router
from apps.asistencia.services import cerrar_sesiones_vencidas
from database import Base, SessionLocal, engine
from routers import auditoria as auditoria_router
from routers import auth as auth_router
from routers import cliente as cliente_router
from routers import equipo as equipo_router
from routers import etiqueta as etiqueta_router
from routers import horario as horario_router
from routers import informes as informes_router
from routers import justificaciones
from routers import panel as panel_router
from routers import perfil as perfil_router
from routers import proyecto as proyecto_router
from routers import rastreador as rastreador_router
from routers import usuarios as usuarios_router
import apps.asistencia.models
import auditoria_models
import cliente_models
import equipo_models
import horario_models
import justificacion_models
import perfil_models
import proyecto_auditoria_models
import proyecto_models
import rastreador_models
import refresh_models

load_dotenv()

Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="Control de Asistencia GM",
    description="API REST para el sistema de control de asistencia",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
        "https://frontendcontrolasistenciagm-production.up.railway.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(rastreador_router.router)
app.include_router(usuarios_router.router)
app.include_router(equipo_router.router)
app.include_router(cliente_router.router)
app.include_router(etiqueta_router.router)
app.include_router(proyecto_router.router)
app.include_router(panel_router.router)
app.include_router(informes_router.router)
app.include_router(auditoria_router.router)
app.include_router(asistencia_router)
app.include_router(horario_router.router)
app.include_router(perfil_router.router)
app.include_router(justificaciones.router)


async def _loop_cerrar_sesiones():
    while True:
        db = SessionLocal()
        try:
            cerrar_sesiones_vencidas(db)
        except Exception:
            db.rollback()
        finally:
            db.close()
        await asyncio.sleep(60)


@app.on_event("startup")
async def startup():
    asyncio.create_task(_loop_cerrar_sesiones())


@app.get("/", tags=["Root"])
def root():
    return {"mensaje": "API Control de Asistencia GM activa", "docs": "/docs"}

