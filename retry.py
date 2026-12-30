"""Reintentos genéricos con backoff exponencial para operaciones de red."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable


def retry_with_backoff(
    fn: Callable[[], Any],
    *,
    is_transient: Callable[[BaseException], bool],
    attempts: int = 3,
    base_delay: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    what: str = "request",
    logger: logging.Logger | None = None,
) -> Any:
    """Ejecuta ``fn`` y reintenta sólo errores clasificados como transitorios."""
    last_err: BaseException | None = None
    for intento in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — el clasificador decide
            if not is_transient(exc):
                raise
            last_err = exc
            if intento >= attempts:
                break
            espera = base_delay * (2 ** (intento - 1))
            if logger is not None:
                logger.warning(
                    "%s: intento %d/%d falló (%s); reintento en %.1fs",
                    what, intento, attempts, exc, espera,
                )
            if espera > 0:
                sleep(espera)

    assert last_err is not None
    if logger is not None:
        logger.error(
            "%s: se agotaron los %d intentos; último error: %s",
            what, attempts, last_err,
        )
    raise last_err
