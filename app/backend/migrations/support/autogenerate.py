"""What autogenerate (`migrations_manager revision`) compares with the models.

Some tables belong to the migrations, not to the models (schema_compat). Without this filter every new revision would
propose dropping them (env.py passes include_object to alembic). The logs of 022, 023 and 029 and the legacy *_v1
tables were dropped by 043_drop_legacy_tables.
"""
from typing import Optional

UNMODELLED_TABLES = frozenset({
    "schema_compat",                # the schema contract's min_code_head (support/compat.py), no model
})


def include_object(obj: object, name: Optional[str], type_: str, reflected: bool, compare_to: object) -> bool:
    """Leaves out the tables above and everything on them (indexes, constraints, columns)"""
    table = name if type_ == "table" else getattr(getattr(obj, "table", None), "name", None)
    return table not in UNMODELLED_TABLES
