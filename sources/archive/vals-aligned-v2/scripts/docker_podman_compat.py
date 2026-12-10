"""Exercise the public Podman CLI contract with an existing Linux Docker engine."""
from __future__ import annotations

import os
from collections.abc import Callable


def enable_docker_podman_backend() -> tuple[Callable[[], None], list[list[str]]]:
    from lab_core.sandbox import sandbox as sandbox_module

    if os.environ.get("LAB_SANDBOX_ENGINE") != "docker":
        return lambda: None, []
    original_run = sandbox_module.subprocess.run
    recorded: list[list[str]] = []
    permitted = {"info", "image", "run", "exec", "rm", "pull", "tag", "build", "version"}

    def run(command, *args, **kwargs):
        if not isinstance(command, (list, tuple)) or not command or command[0] != "podman":
            return original_run(command, *args, **kwargs)
        if len(command) < 2 or command[1] not in permitted:
            raise RuntimeError(f"Unsupported Docker-backed Podman command: {command[:2]}")
        mapped = ["docker", *command[1:]]
        if command[1] == "run" and os.sys.platform == "linux":
            mapped.insert(2, f"--user={os.getuid()}:{os.getgid()}")
        recorded.append(list(mapped))
        return original_run(mapped, *args, **kwargs)

    sandbox_module.subprocess.run = run

    def restore() -> None:
        sandbox_module.subprocess.run = original_run

    return restore, recorded
