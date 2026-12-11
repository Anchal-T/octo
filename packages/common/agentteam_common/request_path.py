def strip_root_path(path: str, root_path: str) -> str:
    """Return ``path`` without its ASGI ``root_path`` prefix.

    ``Request.url.path`` includes any mount prefix, so route checks in
    exception handlers must strip ``root_path`` before comparing.
    """
    if root_path and path.startswith(root_path):
        return path[len(root_path) :] or "/"
    return path
