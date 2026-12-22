from typing import Annotated, Optional, TypeVar

from pydantic import BeforeValidator

T = TypeVar("T")


def _reject_explicit_null(value):
    if value is None:
        raise ValueError("null is not allowed; omit the field to keep the current value")
    return value


NotNull = Annotated[Optional[T], BeforeValidator(_reject_explicit_null)]
