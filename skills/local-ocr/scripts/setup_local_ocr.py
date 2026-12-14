# Copyright (c) 2026 Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Windows XDNA2 FLM setup. Checks are offline; downloads are missing-only."""
from __future__ import annotations

import argparse
import contextlib
import json
import locale
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.request

MODEL = "minicpm-ocr:1.0"
MIN_VERSION = (1, 0, 14)
RELEASE = "https://github.com/ROCm/FastFlowLM/releases/download/v1.0.14/flm-setup.msi"
MODEL_METADATA = "https://huggingface.co/api/models/FastFlowLM/MiniCPM-OCR-1.0-NPU2/tree/main"
INSTALL_GUIDE = "https://fastflowlm.com/docs/install_win/"


def configure_output():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def cache_dir():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FastFlowLM/skills/local-ocr"


def version(value):
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", str(value))
    if not match:
        raise ValueError(f"Unrecognized FLM version: {value}")
    return tuple(map(int, match.groups()))


def output_encodings(raw):
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        yield "utf-32"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        yield "utf-16"
    elif len(raw) >= 4:
        # Native Windows utilities may emit UTF-16/32 without a BOM.
        if raw[:3] == b"\x00\x00\x00":
            yield "utf-32-be"
        elif raw[1:4] == b"\x00\x00\x00":
            yield "utf-32-le"
        elif raw[0] == raw[2] == 0:
            yield "utf-16-be"
        elif raw[1] == raw[3] == 0:
            yield "utf-16-le"
    yield "utf-8-sig"
    yield locale.getpreferredencoding(False)
    if os.name == "nt":
        import ctypes
        yield f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        yield f"cp{ctypes.windll.kernel32.GetACP()}"
    yield "gb18030"
    yield "utf-16"


def decode_diagnostic(raw):
    for encoding in dict.fromkeys(output_encodings(raw)):
        try:
            return raw.decode(encoding)
        except (UnicodeError, LookupError):
            pass
    return raw.decode("utf-8", errors="backslashreplace")


def parse_json(raw):
    # FLM diagnostic prefixes are not part of its JSON. Avoid Windows code-page assumptions.
    if isinstance(raw, bytes):
        for encoding in dict.fromkeys(output_encodings(raw)):
            try:
                # Non-UTF-8 diagnostics outside the JSON must not corrupt a
                # valid UTF-8 payload. Surrogate bytes inside values are rejected.
                value = parse_json(raw.decode(encoding, errors="surrogateescape"))
                json.dumps(value, ensure_ascii=False).encode("utf-8")
                return value
            except (ValueError, UnicodeError, LookupError):
                pass
        raise ValueError("No readable JSON in FLM output.")
    for match in re.finditer(r"[\[{]", raw):
        try:
            value = json.JSONDecoder().raw_decode(raw[match.start():])[0]
            if isinstance(value, dict):
                return value
        except ValueError:
            continue
    raise ValueError("FLM returned no JSON; inspect its diagnostic output.")


def command(argv, *, log=None, timeout=60, env=None):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(list(map(str, argv)), capture_output=True, timeout=timeout,
                            shell=False, env=env, creationflags=flags)
    output = result.stdout + b"\n" + result.stderr
    if log:
        Path(log).write_bytes(output)
    if result.returncode:
        detail = (decode_diagnostic(result.stdout) + "\n" + decode_diagnostic(result.stderr))[-1500:]
        raise RuntimeError(f"FLM command failed ({result.returncode}). {detail}\nLog: {log or 'not saved'}")
    # Keep stderr in the binary log, not in the JSON protocol stream. Appending
    # even one byte also breaks UTF-16/32 output or mixes native code pages.
    return result.stdout if result.stdout.strip() else result.stderr


def inherit_model_path():
    if os.name != "nt" or "FLM_MODEL_PATH" in os.environ:
        return
    import winreg
    # Registry keys are assembled here; documented filesystem paths use forward slashes.
    machine = chr(92).join(("SYSTEM", "CurrentControlSet", "Control", "Session Manager", "Environment"))
    for hive, keypath in ((winreg.HKEY_CURRENT_USER, "Environment"), (winreg.HKEY_LOCAL_MACHINE, machine)):
        try:
            with winreg.OpenKey(hive, keypath) as key:
                value = winreg.QueryValueEx(key, "FLM_MODEL_PATH")[0]
                if isinstance(value, str) and value:
                    os.environ["FLM_MODEL_PATH"] = os.path.expandvars(value)
                    return
        except OSError:
            pass


def find_flm():
    candidates = [os.environ.get("FLM_EXE"), shutil.which("flm.exe")]
    for key in ("ProgramFiles", "LOCALAPPDATA"):
        base = Path(os.environ.get(key, "C:/unavailable"))
        candidates.extend(base / rel for rel in ("FastFlowLM/flm.exe", "FLM/flm.exe", "Programs/FastFlowLM/flm.exe"))
    if os.name == "nt":
        import winreg
        machine = chr(92).join(("SYSTEM", "CurrentControlSet", "Control", "Session Manager", "Environment"))
        for hive, keypath in ((winreg.HKEY_CURRENT_USER, "Environment"), (winreg.HKEY_LOCAL_MACHINE, machine)):
            try:
                with winreg.OpenKey(hive, keypath) as key:
                    candidates.extend(Path(os.path.expandvars(p)) / "flm.exe" for p in winreg.QueryValueEx(key, "Path")[0].split(";") if p)
            except OSError:
                pass
    return next((Path(p).resolve() for p in candidates if p and Path(p).is_file()), None)


@contextlib.contextmanager
def operation_lock(timeout=900):
    """OS-released lock serializes setup, pulls, and NPU requests across invocations."""
    import msvcrt
    folder = cache_dir(); folder.mkdir(parents=True, exist_ok=True)
    with (folder / "operation.lock").open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0"); stream.flush()
        start = time.monotonic()
        while True:
            try:
                stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1); break
            except OSError:
                if time.monotonic() - start > timeout:
                    raise TimeoutError("Another local OCR operation is still active. Wait for it to finish.")
                time.sleep(.2)
        try:
            yield
        finally:
            stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def require_platform():
    if os.name != "nt" or sys.maxsize <= 2**32 or sys.getwindowsversion().build < 22000:
        raise RuntimeError("This skill supports Windows 11 x64 with an AMD XDNA2 NPU.")


def install_runtime():
    folder = cache_dir(); folder.mkdir(parents=True, exist_ok=True)
    installer = folder / "flm-1.0.14.msi"
    if not installer.is_file():
        pending = installer.with_suffix(".part")
        with urllib.request.urlopen(RELEASE, timeout=60) as source, pending.open("wb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
        pending.replace(installer)
    # The official MSI supplies the runtime libraries; no SDK or build tools are installed.
    argv = ["msiexec.exe", "/i", str(installer), "/passive", "/norestart", "/L*v", str(folder / "install.log")]
    if os.environ.get("FLM_MODEL_PATH"):
        argv.append("FLMMODELPATH=" + os.environ["FLM_MODEL_PATH"])
    result = subprocess.run(argv,
                            capture_output=True, timeout=900, shell=False)
    if result.returncode in (1641, 3010):
        raise RuntimeError("FLM was installed; restart Windows, then retry the same OCR request.")
    if result.returncode:
        raise RuntimeError(f"FLM installation failed ({result.returncode}); complete administrator approval and inspect {(folder / 'install.log').as_posix()}.")
    inherit_model_path()
    exe = find_flm()
    if not exe:
        raise RuntimeError("FLM was installed but not found. Restart the terminal or set FLM_EXE to its executable.")
    return exe


def ensure_runtime(*, no_install=False):
    require_platform(); inherit_model_path()
    exe = find_flm(); reused = exe is not None
    if not exe:
        if no_install:
            raise RuntimeError(f"FastFlowLM is missing. Install it from {INSTALL_GUIDE} and retry.")
        exe = install_runtime()
    info = parse_json(command([exe, "version", "--json"]))
    if version(info.get("version", "")) < MIN_VERSION:
        if no_install:
            raise RuntimeError("FastFlowLM 1.0.14 or newer is required; software installation is disabled.")
        exe = install_runtime(); reused = False
        info = parse_json(command([exe, "version", "--json"]))
        if version(info.get("version", "")) < MIN_VERSION:
            raise RuntimeError("The selected FLM_EXE/PATH still resolves to an older FLM. Correct that path before retrying.")
    try:
        device = parse_json(command([exe, "validate", "--json"]))
    except RuntimeError as error:
        raise RuntimeError(f"FLM NPU validation failed. Check the AMD NPU driver and restart requirements at {INSTALL_GUIDE}\n{error}") from error
    if device.get("ready") is not True or device.get("npu_platform") != "aie2p":
        raise RuntimeError("FLM did not confirm a ready XDNA2/aie2p NPU. Do not use a CPU or GPU fallback.")
    return {"exe": exe.as_posix(), "version": info["version"], "software_reused": reused, "device": device}


def ensure_model(exe, output):
    def installed():
        values = parse_json(command([exe, "list", "--json"]))
        models = values.get("models", [])
        if not isinstance(models, list) or any(not isinstance(v, dict) for v in models):
            raise ValueError("FLM returned an invalid local model list.")
        return next((v for v in models if v.get("model", v.get("name")) == MODEL), None)
    item = installed()
    if not item:
        raise RuntimeError(f"This FLM catalog does not support {MODEL} on this NPU. Install a compatible FLM build; do not substitute another model.")
    if item.get("installed") is True:
        return {"model": MODEL, "model_reused": True, "source": "local"}
    use_ms = False
    try:
        with urllib.request.urlopen(MODEL_METADATA, timeout=8) as response:
            response.read(128)
    except (OSError, TimeoutError):
        use_ms = True
    for ms in ([True] if use_ms else [False, True]):
        source = "modelscope" if ms else "huggingface"
        try:
            command([exe, "pull", MODEL] + (["--modelscope"] if ms else []),
                    log=Path(output) / f"download-{source}.log", timeout=7200)
        except (RuntimeError, subprocess.TimeoutExpired):
            if ms:
                raise RuntimeError("Both usable model sources failed. Keep the partial files, inspect download-modelscope.log, and retry after restoring access.")
            continue
        if (installed() or {}).get("installed") is not True:
            raise RuntimeError("FLM did not report a complete compatible model after downloading.")
        return {"model": MODEL, "model_reused": False, "source": source}
    raise RuntimeError("The OCR model is unavailable.")


def main():
    configure_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only runtime/hardware diagnostics; no install or model pull")
    parser.add_argument("--no-install", action="store_true")
    args = parser.parse_args()
    if args.check:
        result = ensure_runtime(no_install=True)
    else:
        require_platform()
        with operation_lock():
            result = ensure_runtime(no_install=args.no_install)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr); raise SystemExit(2)
