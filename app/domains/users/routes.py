from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Path, Query, Request, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.domains.auth.dependencies import (
    get_current_principal,
    require_permission,
    require_role,
)
from app.domains.auth.schemas import CurrentUser
from app.domains.users.schemas import (
    AdminResetPassword,
    PasswordSelfUpdate,
    UserCreate,
    UserDetailResponse,
    UserMeResponse,
    UserResponse,
    UserResponseAudit,
    UserSelfUpdate,
    UserSucursalChange,
    UserUpdate,
)
from app.domains.users.services import UserService
from app.middlewares.limiter import limiter
from app.shared.enums import Action, Module, Role
from app.shared.schemas.errors import ErrorResponse
from app.shared.schemas.pagination import PaginatedResponse


router = APIRouter(prefix="/users", tags=["Users"])

ERROR_RESPONSES = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
}


def _error_responses(*status_codes: int) -> dict[int, dict[str, object]]:
    return {status_code: ERROR_RESPONSES[status_code] for status_code in status_codes}

@router.get(
    "/me",
    response_model=UserMeResponse,
    summary="Consultar mi usuario",
    responses=_error_responses(401, 404, 500),
)
async def get_me(
    current_user: Annotated[CurrentUser, Depends(get_current_principal)],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserMeResponse:
    return await UserService.get_me(db_session, current_user.id)


@router.patch(
    "/me/password",
    response_model=UserResponse,
    summary="Cambiar mi contraseña",
    responses=_error_responses(400, 401, 404, 422, 500),
)
async def change_my_password(
    data: PasswordSelfUpdate,
    current_user: Annotated[CurrentUser, Depends(get_current_principal)],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.change_password(
        db_session,
        current_user.id,
        data,
        current_user.id,
    )


@router.post(
    "/me/avatar",
    response_model=UserResponse,
    summary="Subir o reemplazar mi avatar",
    responses=_error_responses(400, 401, 404, 422, 500),
)
async def upload_my_avatar(
    file: Annotated[UploadFile, File(description="Avatar del usuario")],
    current_user: Annotated[CurrentUser, Depends(get_current_principal)],
    db_session: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserResponse:
    return await UserService.upload_avatar(
        db_session,
        current_user.id,
        file,
        actor_id=current_user.id,
        settings=settings,
    )


@router.delete(
    "/me/avatar",
    response_model=UserResponse,
    summary="Eliminar mi avatar",
    responses=_error_responses(401, 404, 422, 500),
)
async def delete_my_avatar(
    current_user: Annotated[CurrentUser, Depends(get_current_principal)],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.delete_avatar(
        db_session,
        current_user.id,
        actor_id=current_user.id,
    )


@router.patch(
    "/me/sucursal",
    response_model=UserMeResponse,
    summary="Cambiar mi sucursal",
    description=(
        "Permite a un usuario ADMIN o CAJERO cambiar su propia sucursal. "
        "La sucursal destino debe pertenecer al negocio de tipo MAIN."
    ),
    responses=_error_responses(401, 403, 404, 422, 429, 500),
)
@limiter.limit("5/minute")
async def change_my_sucursal(
    request: Request,
    data: UserSucursalChange,
    current_user: Annotated[
        CurrentUser,
        Depends(require_role(Role.ADMIN, Role.CAJERO)),
    ],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserMeResponse:
    return await UserService.change_sucursal(
        db_session,
        current_user.id,
        data,
        actor_id=current_user.id,
    )


@router.patch(
    "/me",
    response_model=UserResponse,
    summary="Actualizar mi usuario",
    responses=_error_responses(401, 404, 422, 500),
)
async def update_me(
    data: UserSelfUpdate,
    current_user: Annotated[CurrentUser, Depends(get_current_principal)],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.update(
        db_session,
        current_user.id,
        data,
        current_user.id,
    )


@router.get(
    "/",
    response_model=PaginatedResponse[UserResponse],
    summary="Listar usuarios",
    responses=_error_responses(401, 403, 422, 500),
)
async def list_users(
    current_user: Annotated[
        CurrentUser,
        Depends(require_permission(Module.USUARIO, Action.READ)),
    ],
    db_session: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
    sucursal_id: Annotated[UUID | None, Query()] = None,
    role: Annotated[Role | None, Query()] = None,
    order_by_points: Annotated[bool, Query()] = False,
    q: Annotated[
        str | None,
        Query(
            max_length=100,
            description="Busca por nombre, apellidos, CI o teléfono.",
        ),
    ] = None,
) -> PaginatedResponse[UserResponse]:
    return await UserService.list(
        db_session,
        page=page,
        per_page=per_page,
        sucursal_id=sucursal_id,
        role=role,
        order_by_points=order_by_points,
        q=q,
    )


@router.post(
    "/",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crear usuario",
    responses=_error_responses(401, 403, 409, 422, 500),
)
async def create_user(
    data: UserCreate,
    current_user: Annotated[CurrentUser, Depends(require_permission(Module.USUARIO, Action.CREATE))],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.create(
        db_session,
        data,
        actor_id=current_user.id,
        actor_role=current_user.role,
    )


@router.patch(
    "/{user_id}/password",
    response_model=UserResponse,
    summary="Restablecer contraseña de usuario",
    responses=_error_responses(401, 403, 404, 422, 500),
)
async def reset_user_password(
    user_id: UUID,
    data: AdminResetPassword,
    current_user: Annotated[
        CurrentUser,
        Depends(require_permission(Module.USUARIO, Action.UPDATE)),
    ],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.reset_password(
        db_session,
        user_id,
        data,
        current_user.id,
        current_user.role,
    )


@router.get(
    "/ci/{ci}",
    response_model=UserResponse,
    summary="Consultar usuario por cedula de identidad",
    responses=_error_responses(401, 403, 404, 422, 500),
)
async def get_user_by_ci(
    ci: Annotated[str, Path(pattern=r"^\d{6,20}$")],
    current_user: Annotated[
        CurrentUser,
        Depends(
            require_role(
                Role.ADMIN,
                Role.CAJERO,
                Role.SOCIO,
            )
        ),
    ],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.get_by_ci(db_session, ci, current_user.role)


@router.get(
    "/{user_id}",
    response_model=UserDetailResponse,
    summary="Consultar usuario",
    responses=_error_responses(401, 403, 404, 422, 500),
)
async def get_user(
    user_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_permission(Module.USUARIO, Action.READ))],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserDetailResponse:
    return await UserService.get_detail(db_session, user_id)


@router.get(
    "/{user_id}/audit",
    response_model=UserResponseAudit,
    summary="Consultar usuario con auditoría",
    responses=_error_responses(401, 403, 404, 422, 500),
)
async def get_user_audit(
    user_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_permission(Module.USUARIO, Action.AUDIT))],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponseAudit:
    return await UserService.get(db_session, user_id, include_deleted=True)


@router.patch(
    "/{user_id}",
    response_model=UserResponse,
    summary="Actualizar usuario",
    responses=_error_responses(401, 403, 404, 409, 422, 500),
)
async def update_user(
    user_id: UUID,
    data: UserUpdate,
    current_user: Annotated[CurrentUser, Depends(require_permission(Module.USUARIO, Action.UPDATE))],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> UserResponse:
    return await UserService.update(
        db_session,
        user_id,
        data,
        current_user.id,
        current_user.role,
    )


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Eliminar usuario",
    responses=_error_responses(401, 403, 404, 422, 500),
)
async def delete_user(
    user_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_permission(Module.USUARIO, Action.DELETE))],
    db_session: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    await UserService.delete(
        db_session,
        user_id,
        current_user.id,
        current_user.role,
    )
