from abc import ABC, abstractmethod
from typing import Any


class BaseConnector(ABC):
    @abstractmethod
    def execute_scalar(self, sql: str) -> Any:
        raise NotImplementedError

    @abstractmethod
    def execute_row(self, sql: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def execute_rows(self, sql: str) -> list[dict[str, Any]]:
        raise NotImplementedError
