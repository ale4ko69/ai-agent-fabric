from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

from .distribution import project_context


LAUNCH_CLIENTS = ("copilot", "codex", "cloud")


def _windows_codex() -> Path | None:
    import winreg

    repository = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    binaries = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, repository) as registry:
                for index in range(winreg.QueryInfoKey(registry)[0]):
                    name = winreg.EnumKey(registry, index)
                    if not (name.startswith("OpenAI.Codex_") and name.endswith("__2p2nqsd0c76g0")):
                        continue
                    with winreg.OpenKey(registry, name) as package:
                        root, _ = winreg.QueryValueEx(package, "PackageRootFolder")
                    binary = Path(root) / "app" / "resources" / "codex.exe"
                    if binary.is_file():
                        version = tuple(map(int, name.split("_")[1].split(".")))
                        binaries.append((version, binary))
        except FileNotFoundError:
            continue
    return max(binaries)[1] if binaries else None


def launch_client(project: Path, client: str) -> int:
    if client == "cloud":
        raise ValueError("No Cloud provider is configured for this project.")
    if client not in LAUNCH_CLIENTS:
        raise ValueError(f"Unsupported launch client: {client}")

    context = project_context(project, client=client)
    root = Path(context["project_root"])
    if context.get("installation_mode") == "project-runtime":
        if client == "codex" and context["project_adapter"]["file_installation"] != "installed":
            raise ValueError("The project-local Codex adapter is not installed or is incomplete. Inspect `project codex-status`.")
        if client == "copilot":
            from .copilot_project import copilot_project_preview

            if copilot_project_preview(root)["status"] != "installed":
                raise ValueError("The project-local Copilot adapter is not installed. Use `project copilot-install`.")

    found = shutil.which(client)
    binary = Path(found).absolute() if found else None
    if binary is None and client == "codex" and os.name == "nt":
        binary = _windows_codex()
    if binary is None:
        raise ValueError(f"{client} CLI executable was not found.")
    return subprocess.run([str(binary)], cwd=root, check=False).returncode
