import asyncio
from datetime import datetime, timezone
from uuid import UUID

from fastapi import UploadFile
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import hash_password, verify_password
from app.domains.auth.services import AuthService
from app.domains.negocio.models import Negocio
from app.domains.sucursal.models import Sucursal
from app.domains.users.models import User
from app.domains.users.schemas import (
    AdminResetPassword,
    PasswordSelfUpdate,
    UserCreate,
    UserDetailResponseAudit,
    UserMeResponse,
    UserRegistrationData,
    UserResponse,
    UserSelfUpdate,
    UserSucursalChange,
    UserUpdate,
)
from app.integrations.cloudinary import CloudinaryService
from app.shared.enums import Role, TipoNegocio
from app.shared.errors.codes import ErrorCode
from app.shared.errors.exceptions import AppException
from app.shared.schemas.pagination import PaginatedResponse
from app.shared.services.search import build_search_filters
from app.shared.services.validators import validator_password


logger = get_logger(__name__)


class UserService:
    """Consultas y reglas de negocio del dominio de usuarios."""

    _ROLES_REQUIRING_SUCURSAL = frozenset({Role.ADMIN, Role.CAJERO, Role.SOCIO})
    _ROLES_WITHOUT_SUCURSAL = frozenset({Role.SUPERADMIN, Role.OWNER, Role.CLIENTE})
    _ROLES_WITH_GLOBAL_VISIBILITY = frozenset(
        {Role.SUPERADMIN, Role.OWNER, Role.ADMIN}
    )
    _ROLES_LIMITED_TO_CLIENTS = frozenset({Role.CAJERO, Role.SOCIO})

    _ROLE_LEVEL = {
        Role.CLIENTE: 1,
        Role.SOCIO: 2,
        Role.CAJERO: 3,
        Role.ADMIN: 4,
        Role.OWNER: 5,
        Role.SUPERADMIN: 6,
    }

    @classmethod
    def _validate_can_manage_role(
        cls,
        actor_role: Role,
        target_role: Role,
    ) -> None:
        if target_role is Role.SUPERADMIN or (
            cls._ROLE_LEVEL[target_role] >= cls._ROLE_LEVEL[actor_role]
        ):
            raise AppException(
                "No tienes permisos para administrar usuarios con ese rol.",
                403,
                ErrorCode.PERMISSION_DENIED,
                {"role": "Solo puedes administrar usuarios con un rol inferior."},
            )

    @staticmethod
    def _validate_role_sucursal(
        role: Role,
        sucursal_id: UUID | None,
    ) -> None:
        if role in UserService._ROLES_REQUIRING_SUCURSAL and sucursal_id is None:
            raise UserService._role_requires_sucursal_exception()
        if role in UserService._ROLES_WITHOUT_SUCURSAL and sucursal_id is not None:
            raise UserService._role_without_sucursal_exception()

    @staticmethod
    def _role_requires_sucursal_exception() -> AppException:
        return AppException(
            "La sucursal es obligatoria para el rol indicado.",
            422,
            ErrorCode.VALIDATION_ERROR,
            {"sucursal_id": "Este rol requiere una sucursal."},
        )

    @staticmethod
    def _role_without_sucursal_exception() -> AppException:
        return AppException(
            "Los usuarios SUPERADMIN, OWNER y CLIENTE no pueden pertenecer a una sucursal.",
            422,
            ErrorCode.VALIDATION_ERROR,
            {"sucursal_id": "Este rol no admite una sucursal."},
        )

    @staticmethod
    def _owner_already_exists_exception() -> AppException:
        return AppException(
            "Ya existe un usuario OWNER activo.",
            409,
            ErrorCode.CONFLICT,
            {"role": "Solo puede existir un usuario OWNER activo."},
        )

    @staticmethod
    def _integrity_exception(error: IntegrityError) -> AppException:
        original_error = error.orig
        constraint_name = getattr(original_error, "constraint_name", None)
        if constraint_name is None:
            constraint_name = getattr(
                getattr(original_error, "__cause__", None),
                "constraint_name",
                None,
            )

        if constraint_name == "uq_usuario_ci":
            return AppException(
                "La cédula de identidad ya está registrada.",
                409,
                ErrorCode.CONFLICT,
                {"ci": "La cédula de identidad ya está registrada."},
            )

        if constraint_name == "uq_usuario_email":
            return AppException(
                "El email ya está registrado.",
                409,
                ErrorCode.CONFLICT,
                {"email": "El email ya está registrado."},
            )

        if constraint_name == "ck_usuario_socio_sucursal_compatible":
            return AppException(
                "Un usuario SOCIO solo puede pertenecer a una sucursal de un negocio SOCIO.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {
                    "sucursal_id": (
                        "La sucursal debe pertenecer a un negocio de tipo SOCIO."
                    )
                },
            )

        if constraint_name == "ck_usuario_main_sucursal_compatible":
            return AppException(
                "Un usuario ADMIN o CAJERO solo puede pertenecer a una sucursal del negocio MAIN.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {
                    "sucursal_id": (
                        "La sucursal debe pertenecer al negocio de tipo MAIN."
                    )
                },
            )

        if constraint_name == "ck_usuario_rol_sin_sucursal":
            return UserService._role_without_sucursal_exception()

        if constraint_name == "ck_usuario_rol_operativo_con_sucursal":
            return UserService._role_requires_sucursal_exception()

        if constraint_name == "uq_usuario_owner_activo":
            return UserService._owner_already_exists_exception()

        return AppException(
            "Los datos del usuario entran en conflicto con un registro existente.",
            409,
            ErrorCode.CONFLICT,
        )

    @classmethod
    async def _commit_transaction(cls, db_session: AsyncSession) -> None:
        try:
            await db_session.commit()
        except IntegrityError as error:
            await db_session.rollback()
            raise cls._integrity_exception(error) from error
        except Exception:
            await db_session.rollback()
            raise

    @classmethod
    async def _commit(
        cls,
        db_session: AsyncSession,
        user: User | None = None,
    ) -> None:
        await cls._commit_transaction(db_session)
        if user is not None:
            await db_session.refresh(user)

    @staticmethod
    async def _validate_unique_ci(
        db_session: AsyncSession,
        ci: str,
        exclude_user_id: UUID | None = None,
    ) -> None:
        statement = select(User.id).where(
            User.ci == ci,
            User.is_deleted.is_(False),
        )
        if exclude_user_id is not None:
            statement = statement.where(User.id != exclude_user_id)

        result = await db_session.execute(statement)
        if result.scalar_one_or_none() is not None:
            raise AppException(
                "La cédula de identidad ya está registrada.",
                409,
                ErrorCode.CONFLICT,
                {"ci": "La cédula de identidad ya está registrada."},
            )

    @staticmethod
    async def _validate_unique_email(
        db_session: AsyncSession,
        email: str | None,
        exclude_user_id: UUID | None = None,
    ) -> None:
        if email is None:
            return

        statement = select(User.id).where(
            User.email == email,
            User.is_deleted.is_(False),
        )
        if exclude_user_id is not None:
            statement = statement.where(User.id != exclude_user_id)

        result = await db_session.execute(statement)
        if result.scalar_one_or_none() is not None:
            raise AppException(
                "El email ya está registrado.",
                409,
                ErrorCode.CONFLICT,
                {"email": "El email ya está registrado."},
            )

    @staticmethod
    async def _validate_single_owner(
        db_session: AsyncSession,
        exclude_user_id: UUID | None = None,
    ) -> None:
        statement = select(User.id).where(
            User.role == Role.OWNER,
            User.is_deleted.is_(False),
        )
        if exclude_user_id is not None:
            statement = statement.where(User.id != exclude_user_id)

        result = await db_session.execute(statement.limit(1))
        if result.scalar_one_or_none() is not None:
            raise UserService._owner_already_exists_exception()

    @staticmethod
    async def _validate_sucursal(
        db_session: AsyncSession,
        sucursal_id: UUID | None,
    ) -> None:
        if sucursal_id is None:
            return

        result = await db_session.execute(
            select(Sucursal.id).where(
                Sucursal.id == sucursal_id,
                Sucursal.is_deleted.is_(False),
            )
        )
        if result.scalar_one_or_none() is None:
            raise AppException(
                "La sucursal indicada no existe o no está disponible.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {"sucursal_id": "La sucursal no está disponible."},
            )

    @staticmethod
    async def get(
        db_session: AsyncSession,
        user_id: UUID,
        *,
        include_deleted: bool = False,
        for_update: bool = False,
    ) -> User:
        statement = select(User).where(User.id == user_id)
        if not include_deleted:
            statement = statement.where(User.is_deleted.is_(False))
        if for_update:
            statement = statement.with_for_update()

        result = await db_session.execute(statement)
        user = result.scalar_one_or_none()
        if user is None:
            raise AppException(
                "Usuario no encontrado.",
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
            )
        return user

    @staticmethod
    async def _get_context(
        db_session: AsyncSession,
        user_filter: ColumnElement[bool],
    ) -> tuple[User, Sucursal | None, Negocio | None]:
        statement = (
            select(User, Sucursal, Negocio)
            .outerjoin(
                Sucursal,
                and_(
                    Sucursal.id == User.sucursal_id,
                    Sucursal.is_deleted.is_(False),
                ),
            )
            .outerjoin(
                Negocio,
                and_(
                    Negocio.id == Sucursal.negocio_id,
                    Negocio.is_deleted.is_(False),
                ),
            )
            .where(
                user_filter,
                User.is_deleted.is_(False),
            )
        )

        result = await db_session.execute(statement)
        row = result.one_or_none()
        if row is None:
            raise AppException(
                "Usuario no encontrado.",
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
            )

        return row[0], row[1], row[2]

    @classmethod
    async def get_me(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
    ) -> UserMeResponse:
        user, sucursal, negocio = await cls._get_context(
            db_session,
            User.id == user_id,
        )
        return UserMeResponse(
            user=user,
            sucursal=sucursal,
            negocio=negocio,
        )

    @classmethod
    async def get_detail(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
    ) -> UserDetailResponseAudit:
        user, sucursal, negocio = await cls._get_context(
            db_session,
            User.id == user_id,
        )
        return UserDetailResponseAudit(
            user=user,
            sucursal=sucursal,
            negocio=negocio,
        )

    @classmethod
    def _visibility_filters(cls, actor_role: Role) -> list[object]:
        """Usuarios que el actor puede encontrar.

        - Roles globales: cualquier usuario.
        - Cajero y socio: solo clientes.
        - Cualquier otro rol: ninguno.
        """
        if actor_role in cls._ROLES_WITH_GLOBAL_VISIBILITY:
            return []
        if actor_role in cls._ROLES_LIMITED_TO_CLIENTS:
            return [User.role == Role.CLIENTE]
        return [User.id.is_(None)]

    @classmethod
    async def get_by_ci(
        cls,
        db_session: AsyncSession,
        ci: str,
        actor_role: Role,
    ) -> User:
        result = await db_session.execute(
            select(User).where(
                User.ci == ci,
                User.is_deleted.is_(False),
                *cls._visibility_filters(actor_role),
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            raise AppException(
                "Usuario no encontrado.",
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
            )
        return user

    @staticmethod
    async def list(
        db_session: AsyncSession,
        *,
        page: int = 1,
        per_page: int = 20,
        include_deleted: bool = False,
        sucursal_id: UUID | None = None,
        role: Role | None = None,
        order_by_points: bool = False,
        q: str | None = None,
    ) -> PaginatedResponse[UserResponse]:
        if page < 1:
            raise AppException(
                "La página debe ser mayor o igual a 1.",
                422,
                ErrorCode.VALIDATION_ERROR,
            )
        if per_page < 1 or per_page > 100:
            raise AppException(
                "La cantidad por página debe estar entre 1 y 100.",
                422,
                ErrorCode.VALIDATION_ERROR,
            )

        filters = []
        if not include_deleted:
            filters.append(User.is_deleted.is_(False))
        if sucursal_id is not None:
            filters.append(User.sucursal_id == sucursal_id)
        if role is not None:
            filters.append(User.role == role)
        filters.extend(
            build_search_filters(
                q,
                User.nombre,
                User.apellidos,
                User.ci,
                User.telefono,
            )
        )

        total_result = await db_session.execute(
            select(func.count()).select_from(User).where(*filters)
        )
        total = int(total_result.scalar_one())

        order_by = (
            (User.puntos.desc(), User.created_at.desc(), User.id)
            if order_by_points
            else (User.created_at.desc(), User.id)
        )
        result = await db_session.execute(
            select(User)
            .where(*filters)
            .order_by(*order_by)
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        users = list(result.scalars().all())
        total_pages = (total + per_page - 1) // per_page
        return PaginatedResponse[UserResponse](
            total=total,
            page=page,
            per_page=per_page,
            total_pages=total_pages,
            data=users,
        )

    @classmethod
    async def create(
        cls,
        db_session: AsyncSession,
        data: UserCreate,
        actor_id: UUID,
        actor_role: Role,
    ) -> User:
        cls._validate_can_manage_role(actor_role, data.role)
        cls._validate_role_sucursal(data.role, data.sucursal_id)
        if data.role is Role.OWNER:
            await cls._validate_single_owner(db_session)
        await cls._validate_unique_ci(db_session, data.ci)
        await cls._validate_unique_email(
            db_session,
            str(data.email) if data.email else None,
        )
        await cls._validate_sucursal(db_session, data.sucursal_id)

        now = datetime.now(timezone.utc)
        initial_password = validator_password(data.telefono)
        password_hash = await asyncio.to_thread(hash_password, initial_password)
        user = User(
            **data.model_dump(),
            password_hash=password_hash,
            puntos=0,
            created_at=now,
            created_by=actor_id,
            updated_at=now,
            updated_by=actor_id,
            is_deleted=False,
        )
        db_session.add(user)
        await cls._commit(db_session, user)

        logger.info("Usuario creado: user_id=%s actor_id=%s", user.id, actor_id)
        return user

    @classmethod
    async def register(
        cls,
        db_session: AsyncSession,
        data: UserRegistrationData,
        *,
        commit: bool = True,
    ) -> User:
        """Registra públicamente un cliente sin aceptar campos internos."""
        await cls._validate_unique_ci(db_session, data.ci)
        await cls._validate_unique_email(
            db_session,
            str(data.email) if data.email else None,
        )

        now = datetime.now(timezone.utc)
        initial_password = validator_password(data.telefono)
        password_hash = await asyncio.to_thread(hash_password, initial_password)
        user = User(
            **data.model_dump(),
            password_hash=password_hash,
            role=Role.CLIENTE,
            puntos=0,
            sucursal_id=None,
            created_at=now,
            updated_at=now,
            is_deleted=False,
        )
        user.created_by = user.id
        user.updated_by = user.id

        db_session.add(user)
        if commit:
            await cls._commit(db_session, user)
        else:
            try:
                await db_session.flush()
            except IntegrityError as error:
                await db_session.rollback()
                raise cls._integrity_exception(error) from error
            except Exception:
                await db_session.rollback()
                raise

        logger.info("Cliente registrado: user_id=%s", user.id)
        return user

    @classmethod
    async def update(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        data: UserUpdate | UserSelfUpdate,
        actor_id: UUID,
        actor_role: Role | None = None,
    ) -> User:
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            user = await cls.get(db_session, user_id)
            if isinstance(data, UserUpdate):
                if actor_role is None:
                    raise RuntimeError("El rol del actor es obligatorio.")
                cls._validate_can_manage_role(actor_role, user.role)
            return user

        user = await cls.get(db_session, user_id, for_update=True)

        if isinstance(data, UserUpdate):
            if actor_role is None:
                raise RuntimeError("El rol del actor es obligatorio.")
            cls._validate_can_manage_role(actor_role, user.role)
            resulting_role = changes.get("role", user.role)
            resulting_sucursal_id = changes.get("sucursal_id", user.sucursal_id)
            cls._validate_can_manage_role(actor_role, resulting_role)
            cls._validate_role_sucursal(
                resulting_role,
                resulting_sucursal_id,
            )
            if resulting_role is Role.OWNER and user.role is not Role.OWNER:
                await cls._validate_single_owner(
                    db_session,
                    exclude_user_id=user.id,
                )

        if "ci" in changes:
            await cls._validate_unique_ci(
                db_session,
                changes["ci"],
                exclude_user_id=user.id,
            )
        if "email" in changes:
            await cls._validate_unique_email(
                db_session,
                str(changes["email"]) if changes["email"] else None,
                exclude_user_id=user.id,
            )
        if "sucursal_id" in changes:
            await cls._validate_sucursal(db_session, changes["sucursal_id"])

        for field_name, value in changes.items():
            setattr(user, field_name, value)

        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id
        await cls._commit(db_session, user)

        logger.info("Usuario actualizado: user_id=%s actor_id=%s", user.id, actor_id)
        return user

    @staticmethod
    async def _validate_sucursal_main(
        db_session: AsyncSession,
        sucursal_id: UUID,
    ) -> None:
        result = await db_session.execute(
            select(Sucursal.id)
            .join(Negocio, Negocio.id == Sucursal.negocio_id)
            .where(
                Sucursal.id == sucursal_id,
                Sucursal.is_deleted.is_(False),
                Negocio.is_deleted.is_(False),
                Negocio.tipo == TipoNegocio.MAIN,
            )
        )
        if result.scalar_one_or_none() is None:
            raise AppException(
                "La sucursal indicada no existe o no pertenece al negocio MAIN.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {"sucursal_id": "La sucursal debe pertenecer al negocio de tipo MAIN."},
            )

    @classmethod
    async def change_sucursal(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        data: UserSucursalChange,
        actor_id: UUID,
    ) -> UserMeResponse:
        user = await cls.get(db_session, user_id, for_update=True)
        previous_sucursal_id = user.sucursal_id

        if previous_sucursal_id == data.sucursal_id:
            await db_session.rollback()
            return await cls.get_me(db_session, user_id)

        await cls._validate_sucursal_main(db_session, data.sucursal_id)

        user.sucursal_id = data.sucursal_id
        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id
        await cls._commit(db_session, user)

        logger.info(
            "Sucursal de usuario cambiada: user_id=%s sucursal_anterior=%s sucursal_nueva=%s",
            user.id,
            previous_sucursal_id,
            data.sucursal_id,
        )
        return await cls.get_me(db_session, user_id)

    @classmethod
    async def delete(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        actor_id: UUID,
        actor_role: Role,
    ) -> User:
        user = await cls.get(db_session, user_id, for_update=True)
        cls._validate_can_manage_role(actor_role, user.role)
        now = datetime.now(timezone.utc)

        user.is_deleted = True
        user.deleted_at = now
        user.deleted_by = actor_id
        user.updated_at = now
        user.updated_by = actor_id

        await AuthService.revoke_for_user(
            db_session,
            user.id,
            "user_deleted",
        )
        await cls._commit(db_session, user)

        logger.info("Usuario eliminado: user_id=%s actor_id=%s", user.id, actor_id)
        return user

    @classmethod
    async def change_password(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        data: PasswordSelfUpdate,
        actor_id: UUID,
    ) -> User:
        user = await cls.get(db_session, user_id, for_update=True)
        current_password_is_valid = await asyncio.to_thread(
            verify_password,
            data.current_password,
            user.password_hash,
        )
        if not current_password_is_valid:
            raise AppException(
                "La contraseña actual no es correcta.",
                400,
                ErrorCode.AUTHENTICATION_FAILED,
                {"current_password": "La contraseña actual no es correcta."},
            )

        if data.new_password == data.current_password:
            raise AppException(
                "La nueva contraseña debe ser diferente de la actual.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {"new_password": "Debe ser diferente de la contraseña actual."},
            )

        user.password_hash = await asyncio.to_thread(
            hash_password,
            data.new_password,
        )
        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id

        await AuthService.revoke_for_user(
            db_session,
            user.id,
            "password_changed",
        )
        await cls._commit(db_session, user)

        logger.info(
            "Contraseña cambiada: user_id=%s actor_id=%s",
            user.id,
            actor_id,
        )
        return user

    @classmethod
    async def upload_avatar(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        file: UploadFile,
        actor_id: UUID,
        settings: Settings,
    ) -> User:
        user = await cls.get(db_session, user_id, for_update=True)
        previous_avatar_url = user.avatar_url
        upload_result = await CloudinaryService.upload_image(
            file,
            folder=f"users/{user.id}/avatar",
            settings=settings,
        )
        new_avatar_url = upload_result["url"]

        user.avatar_url = new_avatar_url
        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id

        try:
            await cls._commit_transaction(db_session)
        except Exception:
            await CloudinaryService.safe_delete_image(new_avatar_url)
            raise

        await db_session.refresh(user)
        if previous_avatar_url and previous_avatar_url != new_avatar_url:
            await CloudinaryService.safe_delete_image(previous_avatar_url)

        logger.info(
            "Avatar actualizado: user_id=%s actor_id=%s",
            user.id,
            actor_id,
        )
        return user

    @classmethod
    async def delete_avatar(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        actor_id: UUID,
    ) -> User:
        user = await cls.get(db_session, user_id, for_update=True)
        previous_avatar_url = user.avatar_url
        if previous_avatar_url is None:
            return user

        user.avatar_url = None
        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id
        await cls._commit(db_session, user)
        await CloudinaryService.safe_delete_image(previous_avatar_url)

        logger.info(
            "Avatar eliminado: user_id=%s actor_id=%s",
            user.id,
            actor_id,
        )
        return user

    @classmethod
    async def reset_password(
        cls,
        db_session: AsyncSession,
        user_id: UUID,
        data: AdminResetPassword,
        actor_id: UUID,
        actor_role: Role,
    ) -> User:
        user = await cls.get(db_session, user_id, for_update=True)
        cls._validate_can_manage_role(actor_role, user.role)
        password_is_unchanged = await asyncio.to_thread(
            verify_password,
            data.new_password,
            user.password_hash,
        )
        if password_is_unchanged:
            raise AppException(
                "La nueva contraseña debe ser diferente de la actual.",
                422,
                ErrorCode.VALIDATION_ERROR,
                {"new_password": "Debe ser diferente de la contraseña actual."},
            )

        user.password_hash = await asyncio.to_thread(
            hash_password,
            data.new_password,
        )
        user.updated_at = datetime.now(timezone.utc)
        user.updated_by = actor_id

        await AuthService.revoke_for_user(
            db_session,
            user.id,
            "admin_password_reset",
        )
        await cls._commit(db_session, user)

        logger.info(
            "Contraseña restablecida: user_id=%s actor_id=%s",
            user.id,
            actor_id,
        )
        return user
