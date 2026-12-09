"""Choose a conservative host profile when the owner has not selected one."""

import os

from sevn.config import HostLevel


def default_level(*, container: bool | None = None) -> HostLevel:
    if container is None:
        from sevn.system import in_container

        container = in_container()
    return "full" if container or os.environ.get("SEVN_HOST_KIND") == "vm" else "standard"
