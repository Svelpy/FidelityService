import unicodedata

from sqlalchemy import ColumnElement, func, or_


# PostgreSQL ejecuta la misma equivalencia con translate(), que es nativa: la
# búsqueda ignora tildes sin depender de la extensión unaccent.
_ACCENTED = "ÁÉÍÓÚÜÑáéíóúüñ"
_UNACCENTED = "AEIOUUNaeiouun"
_ACCENTS_TABLE = str.maketrans(_ACCENTED, _UNACCENTED)


def _search_words(text: str) -> list[str]:
    """Separa el texto en palabras sin tildes ni mayúsculas."""
    # PostgreSQL no admite el carácter nulo en valores de texto.
    normalized_text = unicodedata.normalize("NFC", text.replace("\x00", " "))
    return normalized_text.translate(_ACCENTS_TABLE).lower().split()


def build_search_filters(
    text: str | None,
    *columns: object,
) -> list[ColumnElement[bool]]:
    """Construye los filtros de una búsqueda parcial sobre varias columnas.

    Cada palabra debe aparecer en al menos una columna, por lo que "juan perez"
    encuentra un registro con nombre "Juan" y apellidos "Pérez". Sin texto, o
    con texto en blanco, no se aplica ningún filtro.
    """
    if text is None:
        return []
    searchable_columns = [
        func.lower(func.translate(column, _ACCENTED, _UNACCENTED))
        for column in columns
    ]
    return [
        or_(
            *(
                column.contains(word, autoescape=True)
                for column in searchable_columns
            )
        )
        for word in _search_words(text)
    ]
