"""Exception hierarchy. Every error the core raises for user-correctable
problems derives from TreenodeError so the UI can show it in the status bar."""


class TreenodeError(Exception):
    pass


class ReadOnlyError(TreenodeError):
    def __init__(self, msg: str = "database is open read-only"):
        super().__init__(msg)


class SchemaError(TreenodeError):
    pass


class NotFoundError(TreenodeError):
    pass


class ValidationError(TreenodeError):
    pass


class NameConflictError(ValidationError):
    pass


class MoveError(TreenodeError):
    pass


class TypeInUseError(TreenodeError):
    def __init__(self, type_name: str, count: int):
        super().__init__(f"type {type_name!r} is used by {count} node(s)")
        self.count = count
