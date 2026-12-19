from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute


class SensitiveInputRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI's default validation response echoes submitted credentials.
                raise HTTPException(422, "入力内容が正しくありません。内容を確認してください。") from None

        return handle
