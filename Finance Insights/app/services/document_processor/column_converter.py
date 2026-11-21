
import sys
from collections.abc import Callable

import pandas as pd

from app.services.apploadconfig import config


def convert_column(
    column: pd.Series,
    signature,
) -> pd.Series:
    """
    Convert a column using the last detected non-zero data type
    in its ColumnSignature distribution.
    """

    distribution = signature.signature["data_type_distribution"]

    data_type_index = next(
        (i for i, value in reversed(list(enumerate(distribution))) if value > 0),
        None,
    )

    if data_type_index is None:
        return column

    data_type = config["column_signature"]["data_types"][data_type_index]
    function_name = data_type.get("function")

    # No conversion configured for this data type.
    if not function_name:
        return column

    conversion_function: Callable[..., pd.Series] | None = getattr(
        sys.modules[__name__],
        function_name,
        None,
    )

    if not callable(conversion_function):
        raise ValueError(f"Unknown conversion function: {function_name}")

    trimmed_column = column.astype("string").str.strip()

    # Preserve entirely empty columns as they are.
    if trimmed_column.eq("").fillna(True).all():
        return column

    return conversion_function(
        trimmed_column,
        **data_type.get("kwargs", {}),
    )


def to_datetime(column: pd.Series) -> pd.Series:
    return pd.to_datetime(
        column,
        format="mixed",
        dayfirst=True,
        errors="coerce",
    )


def to_year_month(column: pd.Series) -> pd.Series:
    return pd.to_datetime(
        column,
        format="mixed",
        dayfirst=True,
        errors="coerce",
    ).dt.to_period("M")


def to_integer(column: pd.Series) -> pd.Series:
    return pd.to_numeric(
        column,
        errors="coerce",
    ).astype("Int64")


def to_float(column: pd.Series) -> pd.Series:
    return pd.to_numeric(
        column,
        errors="coerce",
    )


def to_amount(column: pd.Series) -> pd.Series:
    column = column.str.replace(",", "", regex=False)

    return pd.to_numeric(
        column,
        errors="coerce",
    )


def to_string(column: pd.Series) -> pd.Series:
    return column.astype("string")
