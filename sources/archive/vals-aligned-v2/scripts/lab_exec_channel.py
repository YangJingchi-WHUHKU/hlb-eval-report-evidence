import asyncio
import inspect
import re
from contextlib import asynccontextmanager
from pathlib import Path

from harbor.environments.factory import EnvironmentFactory
from harbor.environments.ssh import SSHAccess, stop_process


class ScopedExecAccess(SSHAccess):
    def __init__(self, container_name: str, scratch_dir: Path):
        self.container_name = container_name
        self.scratch_dir = str(scratch_dir)
        self._temporary = scratch_dir

    @asynccontextmanager
    async def process(self, command: str, *, forward=None):
        if forward is not None:
            raise ValueError("The LAB observer does not open network forwarding")
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", "--interactive", "--workdir=/workspace", self.container_name, "sh", "-c", command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            yield process
        finally:
            await stop_process(process)


def use_scoped_exec(container_name: str, scratch_dir: Path):
    if not re.fullmatch(r"lab-sandbox-[a-f0-9-]+", container_name):
        raise ValueError("Unexpected sandbox container name")
    original = inspect.getattr_static(EnvironmentFactory, "connect_ssh")

    @asynccontextmanager
    async def connect(handle):
        if handle.provider != "lab-controlled-exec" or handle.reference.get("container") != container_name:
            raise ValueError("Observer requested an unapproved container or transport")
        if handle.workspace not in (None, "/workspace"):
            raise ValueError("Observer only supports the pinned /workspace sandbox")
        access = ScopedExecAccess(container_name, scratch_dir)
        try:
            yield access
        finally:
            access._temporary = None

    def connect_scoped(handle):
        return connect(handle)

    EnvironmentFactory.connect_ssh = connect_scoped
    return lambda: setattr(EnvironmentFactory, "connect_ssh", original)
