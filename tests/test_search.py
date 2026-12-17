from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.domains.canje.services import CanjeService
from app.domains.operacion.services import OperacionService
from app.domains.users.models import User
from app.domains.users.services import UserService
from app.domains.vale.services import ValeService
from app.shared.enums import Role
from app.shared.services.search import build_search_filters


def _compile(statement: object) -> tuple[str, list[object]]:
    compiled = statement.compile(dialect=postgresql.dialect())
    return str(compiled), list(compiled.params.values())


@pytest.mark.parametrize("text", [None, "", "   ", "\x00"])
def test_sin_texto_no_aplica_filtros(text: str | None) -> None:
    assert build_search_filters(text, User.nombre) == []


def test_normaliza_tildes_y_mayusculas_en_texto_y_columna() -> None:
    # La "é" de "José" va descompuesta (e + tilde combinada).
    filters = build_search_filters("  JOSE\u0301 Ñandú ", User.nombre)

    sql, parameters = _compile(select(User.id).where(*filters))
    assert len(filters) == 2
    assert "lower(translate(public.usuario.nombre" in sql
    assert "jose" in parameters
    assert "nandu" in parameters


def test_cada_palabra_puede_coincidir_en_una_columna_distinta() -> None:
    filters = build_search_filters("juan perez", User.nombre, User.apellidos)

    assert len(filters) == 2
    for condition in filters:
        sql, _ = _compile(condition)
        assert "usuario.nombre" in sql
        assert "usuario.apellidos" in sql
        assert " OR " in sql


def test_escapa_los_comodines_de_like() -> None:
    sql, parameters = _compile(build_search_filters("50%_", User.nombre)[0])

    assert "50/%/_" in parameters
    assert "ESCAPE '/'" in sql


async def _list_users(session: MagicMock, q: str | None) -> object:
    return await UserService.list(session, q=q)


async def _list_vales(session: MagicMock, q: str | None) -> object:
    return await ValeService.list(session, q=q)


async def _list_operaciones(session: MagicMock, q: str | None) -> object:
    return await OperacionService.list(session, uuid4(), Role.CAJERO, q=q)


async def _list_canjes(session: MagicMock, q: str | None) -> object:
    return await CanjeService.list(session, uuid4(), Role.SOCIO, uuid4(), q=q)


@pytest.mark.parametrize(
    ("list_records", "columns"),
    [
        (
            _list_users,
            ["usuario.nombre", "usuario.apellidos", "usuario.ci", "usuario.telefono"],
        ),
        (_list_vales, ["vale.nombre", "vale.descripcion"]),
        (
            _list_operaciones,
            [
                "usuario_1.nombre",
                "usuario_1.apellidos",
                "usuario_1.ci",
                "operacion.referencia",
            ],
        ),
        (
            _list_canjes,
            [
                "usuario.nombre",
                "usuario.apellidos",
                "usuario.ci",
                "canje.codigo_canje",
                "canje.referencia",
            ],
        ),
    ],
)
async def test_listados_aplican_la_busqueda_al_total_y_a_los_datos(
    list_records: Callable[[MagicMock, str | None], Awaitable[object]],
    columns: list[str],
) -> None:
    for q in ("ana", None):
        count_result = MagicMock()
        count_result.scalar_one.return_value = 0
        rows_result = MagicMock()
        rows_result.all.return_value = []
        rows_result.scalars.return_value.all.return_value = []
        session = MagicMock()
        session.execute = AsyncMock(side_effect=[count_result, rows_result])

        await list_records(session, q)

        assert session.execute.await_count == 2
        for call in session.execute.await_args_list:
            sql, parameters = _compile(call.args[0])
            where = sql.split("WHERE", 1)[1]
            assert where.count("translate(") == (len(columns) if q else 0)
            assert ("ana" in parameters) is bool(q)
            if q:
                for column in columns:
                    assert f"translate(public.{column}" in where or (
                        f"translate({column}" in where
                    )
                # Los roles con visibilidad restringida la conservan al buscar.
                if list_records is _list_operaciones:
                    assert "operacion.emisor_id =" in where
                if list_records is _list_canjes:
                    assert "vale.negocio_id = (SELECT" in where
