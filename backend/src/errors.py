from fastapi import Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from psycopg import OperationalError

try:  # The full container image installs psycopg[pool]; lightweight test
    # runtimes may only have the psycopg driver.  The fallback keeps the app
    # importable for the in-process signing workflow tests.
    from psycopg_pool import PoolTimeout
except ImportError:  # pragma: no cover - depends on the runtime environment

    class PoolTimeout(Exception):
        """Fallback for psycopg_pool.PoolTimeout when the pool extra is absent."""


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


async def problem_response(request: Request, error: Problem) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    return JSONResponse(
        {"code": error.code, "detail": error.detail, "request_id": request.state.request_id},
        status_code=error.status, headers=headers,
    )


async def unavailable(request: Request, _error) -> JSONResponse:
    return await problem_response(request, Problem(503, "dependency_unavailable", "Storage is temporarily unavailable."))


def configure_errors(app) -> None:
    app.add_exception_handler(Problem, problem_response)
    for error in (RedisError, OperationalError, PoolTimeout):
        app.add_exception_handler(error, unavailable)
