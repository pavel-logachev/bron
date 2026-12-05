"""Типизированные ошибки MCP ЮKassa."""


class YooKassaError(Exception):
    """Ошибка запроса к ЮKassa."""

    def __init__(
        self, code: str, description: str, field: str | None = None, retryable: bool = False
    ) -> None:
        self.code = code
        self.description = description
        self.field = field
        self.retryable = retryable
        super().__init__(f"{code}: {description}" + (f" ({field})" if field else ""))


class NotFound(YooKassaError):
    """Объект не найден."""


class Forbidden(YooKassaError):
    """Операция запрещена."""


class InvalidRequest(YooKassaError):
    """ЮKassa отклонила параметры запроса."""


class Transport(YooKassaError):
    """Сеть, HTTP или протокол не дали результата операции."""
