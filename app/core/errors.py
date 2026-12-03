from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_MEDIA_TYPE = "application/problem+json"
PROBLEM_BASE_URI = "https://api.payreminder.dev/problems"


class ProblemDetail(BaseModel):
    """RFC 7807 Problem Details for HTTP APIs."""

    model_config = ConfigDict(extra="allow")

    type: str = Field(default="about:blank")
    title: str
    status: int
    detail: str
    instance: str | None = None
    code: str | None = None
    errors: list[dict[str, Any]] | None = None


class ProblemDetailException(Exception):
    """Base domain exception serialized as RFC 7807 Problem Details."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    error_type: str = f"{PROBLEM_BASE_URI}/bad-request"
    title: str = "Bad Request"
    code: str = "bad_request"

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
        title: str | None = None,
        code: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code
        if error_type is not None:
            self.error_type = error_type
        if title is not None:
            self.title = title
        if code is not None:
            self.code = code
        self.errors = errors
        self.headers = headers or {}


class NotFoundProblem(ProblemDetailException):
    status_code = status.HTTP_404_NOT_FOUND
    error_type = f"{PROBLEM_BASE_URI}/not-found"
    title = "Resource Not Found"
    code = "not_found"


class ConflictProblem(ProblemDetailException):
    status_code = status.HTTP_409_CONFLICT
    error_type = f"{PROBLEM_BASE_URI}/conflict"
    title = "Conflict"
    code = "conflict"


class OptimisticLockProblem(ConflictProblem):
    error_type = f"{PROBLEM_BASE_URI}/optimistic-lock-conflict"
    title = "Optimistic Lock Conflict"
    code = "optimistic_lock_conflict"


class IdempotencyConflictProblem(ConflictProblem):
    error_type = f"{PROBLEM_BASE_URI}/idempotency-conflict"
    title = "Idempotency Key Conflict"
    code = "idempotency_conflict"


class IdempotencyInFlightProblem(ConflictProblem):
    error_type = f"{PROBLEM_BASE_URI}/idempotency-in-flight"
    title = "Request Already In Progress"
    code = "idempotency_in_flight"


class UnprocessableProblem(ProblemDetailException):
    status_code = 422
    error_type = f"{PROBLEM_BASE_URI}/unprocessable-entity"
    title = "Unprocessable Entity"
    code = "unprocessable_entity"


class BadRequestProblem(ProblemDetailException):
    status_code = status.HTTP_400_BAD_REQUEST
    error_type = f"{PROBLEM_BASE_URI}/bad-request"
    title = "Bad Request"
    code = "bad_request"


def _build_problem_response(
    *,
    request: Request,
    status_code: int,
    title: str,
    detail: str,
    error_type: str,
    code: str | None = None,
    errors: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    problem = ProblemDetail(
        type=error_type,
        title=title,
        status=status_code,
        detail=detail,
        instance=str(request.url.path),
        code=code,
        errors=errors,
    )
    return JSONResponse(
        status_code=status_code,
        content=problem.model_dump(exclude_none=True),
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemDetailException)
    async def handle_problem_exception(
        request: Request, exc: ProblemDetailException
    ) -> JSONResponse:
        return _build_problem_response(
            request=request,
            status_code=exc.status_code,
            title=exc.title,
            detail=exc.detail,
            error_type=exc.error_type,
            code=exc.code,
            errors=exc.errors,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        formatted_errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", [])),
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "value_error"),
            }
            for err in exc.errors()
        ]
        return _build_problem_response(
            request=request,
            status_code=422,
            title="Validation Error",
            detail="One or more request parameters failed validation.",
            error_type=f"{PROBLEM_BASE_URI}/validation-error",
            code="validation_error",
            errors=formatted_errors,
        )

    @app.exception_handler(ValidationError)
    async def handle_pydantic_validation(
        request: Request, exc: ValidationError
    ) -> JSONResponse:
        formatted_errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", [])),
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "value_error"),
            }
            for err in exc.errors()
        ]
        return _build_problem_response(
            request=request,
            status_code=422,
            title="Validation Error",
            detail="Request payload failed validation.",
            error_type=f"{PROBLEM_BASE_URI}/validation-error",
            code="validation_error",
            errors=formatted_errors,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        title_map = {
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            412: "Precondition Failed",
            422: "Unprocessable Entity",
            429: "Too Many Requests",
        }
        return _build_problem_response(
            request=request,
            status_code=exc.status_code,
            title=title_map.get(exc.status_code, "HTTP Error"),
            detail=str(exc.detail),
            error_type=f"{PROBLEM_BASE_URI}/http-{exc.status_code}",
            code=f"http_{exc.status_code}",
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        request: Request, exc: Exception
    ) -> JSONResponse:
        return _build_problem_response(
            request=request,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            title="Internal Server Error",
            detail="An unexpected error occurred while processing the request.",
            error_type=f"{PROBLEM_BASE_URI}/internal-server-error",
            code="internal_server_error",
        )
