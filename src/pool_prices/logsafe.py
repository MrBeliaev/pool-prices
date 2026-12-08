def describe_error(error: BaseException) -> str:
    name = type(error).__name__
    status = getattr(error, "status", None)
    return f"{name} (status {status})" if isinstance(status, int) else name
