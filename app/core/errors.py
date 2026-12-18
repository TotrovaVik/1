class ConflictError(Exception):
    """Конфликт состояния с сообщением, которое можно показать пользователю."""


class AuthenticationRequired(Exception):
    """Сеанс отсутствует или больше не действует."""


class AccessDenied(Exception):
    """У текущего сотрудника нет права на действие."""


class NotFound(Exception):
    """Объект не найден."""


class InvalidDocument(Exception):
    """Формат, имя или структура файла не прошли проверку."""


class TooLarge(Exception):
    """Размер вложения или запроса превысил лимит."""


class StorageUnavailable(Exception):
    """Хранилище не смогло записать или открыть файл."""


class InvalidAction(Exception):
    """Данные команды неполны или недопустимы."""
