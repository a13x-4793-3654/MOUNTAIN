import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..auth import require_admin
from ..config import settings
from ..db import engine
from .status import get_snapshot, is_healthy

logger = logging.getLogger("mountain.emergency_monitor")


class NoStoreRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request):
            try:
                response = await original(request)
            except StarletteHTTPException as error:
                error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
                raise
            except RequestValidationError as error:
                response = await request_validation_exception_handler(request, error)
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


router = APIRouter(prefix="/api/admin/emergency-monitor", dependencies=[Depends(require_admin)],
                   route_class=NoStoreRoute)
health_router = APIRouter(route_class=NoStoreRoute)


@router.get("")
def monitor_status(response: Response, events_offset: int = Query(0, ge=0),
                   notifications_offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    response.headers["Cache-Control"] = "no-store"
    try:
        return get_snapshot(engine, enabled=getattr(settings, "emergency_monitor_enabled", False),
                            events_offset=events_offset, notifications_offset=notifications_offset, limit=limit)
    except SQLAlchemyError:
        logger.error("emergency_monitor operation=snapshot_database_failed")
        raise HTTPException(503, "Emergency monitor status unavailable.",
                            headers={"Cache-Control": "no-store"}) from None


@health_router.get("/api/health/emergency-monitor")
def monitor_health():
    try:
        healthy = is_healthy(get_snapshot(
            engine, enabled=getattr(settings, "emergency_monitor_enabled", False), limit=1,
        ))
    except SQLAlchemyError:
        logger.error("emergency_monitor operation=health_database_failed")
        healthy = False
    return JSONResponse({"status": "healthy" if healthy else "unavailable"},
                        status_code=200 if healthy else 503, headers={"Cache-Control": "no-store"})
