# /// script
# requires-python = ">=3.10"
# dependencies = ["huggingface_hub>=0.32,<2", "hf_xet>=1.3,<2"]
# ///
"""Install the models, custom nodes, and workflows of one or more profiles into ComfyUI.

Runs on the Vast.ai instance. Safe to run again: verified files are reused.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VAST_PYTHON = Path("/venv/main/bin/python")
GIB = 1024**3
SPARE_DISK_BYTES = 10 * GIB
MODEL_JOBS = 3
DOWNLOAD_ATTEMPTS = 4
PROGRESS_SECONDS = 15
SLOW_CHECK_SECONDS = 60
SLOW_BYTES_PER_SECOND = 30_000_000
NODE_JOBS = 4
GIT_ATTEMPTS = 4
# Packages that belong to the image's GPU stack and must not be changed by node requirements.
PROTECTED_PACKAGES = {"torch", "torchvision", "torchaudio", "torchcodec", "xformers", "triton"}


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def marker_matches(path: Path, expected: dict) -> bool:
    try:
        return load_json(path) == expected
    except (OSError, ValueError):
        return False


def run(command, **kwargs):
    print("+", *command, flush=True)
    return subprocess.run([str(part) for part in command], check=True, **kwargs)


def find_comfyui() -> Path:
    explicit = os.getenv("COMFYUI_DIR")
    path = Path(explicit) if explicit else Path(os.getenv("WORKSPACE") or "/workspace") / "ComfyUI"
    if (path / "main.py").is_file() and (path / "models").is_dir():
        return path.resolve()
    raise SystemExit(f"ComfyUI was not found at {path}. Set COMFYUI_DIR=/path/to/ComfyUI")


def find_comfy_python() -> Path:
    path = Path(os.getenv("COMFY_PYTHON") or VAST_PYTHON)
    if path.is_file():
        # Do not resolve symlinks: that could leave the virtual environment.
        return path.absolute()
    raise SystemExit(f"ComfyUI's Python was not found at {path}. Set COMFY_PYTHON=/path/to/python")


def comfyui_version(comfy: Path) -> str:
    """Return the ComfyUI release as "major.minor", or an empty string when unknown."""
    try:
        text = (comfy / "comfyui_version.py").read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r"__version__\s*=\s*[\"'](\d+\.\d+)", text)
    return match.group(1) if match else ""


def list_profiles(available: dict[str, dict]):
    """Print the profiles that fit this machine's ComfyUI as "name<TAB>label" for the menu."""
    version = comfyui_version(find_comfyui())
    matching = {name for name, profile in available.items() if profile.get("comfyui") == version}
    for name, profile in available.items():
        if name in matching or (not matching and "comfyui" not in profile):
            print(f"{name}\t{profile['title']}：{profile['description']}")


def check_comfyui_version(profiles: list[dict], comfy: Path):
    version = comfyui_version(comfy)
    for profile in profiles:
        required = profile.get("comfyui")
        if required and required != version:
            raise SystemExit(
                f"“{profile['title']}”需要 ComfyUI {required}，这台机器是 {version or '未知版本'}。"
                "请删除这台机器，用 README 里对应的模板重新租一台。"
            )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(16 * 1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def is_verified(path: Path, asset: dict) -> bool:
    return (
        path.is_file()
        and path.stat().st_size == asset["size"]
        and sha256(path) == asset["sha256"].lower()
    )


def check_disk_space(assets: list[dict], comfy: Path):
    missing = 0
    for asset in assets:
        target = comfy / asset["target"]
        existing = target.stat().st_size if target.is_file() else 0
        missing += max(0, asset.get("size", 0) - existing)
    needed = missing + SPARE_DISK_BYTES
    free = shutil.disk_usage(comfy).free
    print(f"Disk: {needed / GIB:.1f} GiB needed, {free / GIB:.1f} GiB free", flush=True)
    if needed > free:
        raise SystemExit("Insufficient disk space. Create an instance with a larger disk or choose fewer profiles.")


def configure_downloads():
    """Must run before huggingface_hub is imported, because it reads these once."""
    os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
    os.environ.pop("HF_HUB_DISABLE_XET", None)
    # A stalled connection should be retried soon instead of blocking for minutes.
    os.environ["HF_HUB_DOWNLOAD_TIMEOUT"] = "30"
    # Parallel progress bars overwrite each other. report_progress prints one line instead.
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"


def staging_dir(asset: dict, comfy: Path) -> Path:
    # Next to the target, so the finished file is moved without copying.
    target = comfy / asset["target"]
    return target.parent / f".{target.name}.download"


def downloaded_bytes(asset: dict, comfy: Path) -> int:
    target = comfy / asset["target"]
    if target.is_file():
        return min(target.stat().st_size, asset["size"])
    total = 0
    for path in staging_dir(asset, comfy).rglob("*"):
        try:
            total += path.stat().st_size if path.is_file() else 0
        except OSError:
            pass  # Moved or removed by the download thread.
    return min(total, asset["size"])


def report_progress(assets: list[dict], comfy: Path, stop: threading.Event):
    """Print the total progress, and say so early when the machine's network is slow."""
    total = sum(asset["size"] for asset in assets)
    initial = previous = sum(downloaded_bytes(asset, comfy) for asset in assets)
    started = previous_time = time.monotonic()
    checked = False
    while not stop.wait(PROGRESS_SECONDS):
        now, done = time.monotonic(), sum(downloaded_bytes(asset, comfy) for asset in assets)
        if done <= initial:
            started = previous_time = now  # Still checking existing files.
            continue
        if done >= total:
            return
        speed = max(0, done - previous) / (now - previous_time)
        average = (done - initial) / (now - started)
        minutes = (total - done) / average / 60
        print(f"[进度] {done / 1e9:.1f} / {total / 1e9:.1f} GB，{speed / 1e6:.0f} MB/s，约剩 {minutes:.0f} 分钟", flush=True)
        if not checked and now - started >= SLOW_CHECK_SECONDS:
            checked = True
            if average < SLOW_BYTES_PER_SECOND and minutes > 10:
                print("[网速慢] 这台机器下载很慢。建议直接删除（Destroy）它，换一台下载速度更高的。", flush=True)
        previous, previous_time = done, now


def install_model(asset: dict, comfy: Path):
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            return download_model(asset, comfy)
        except Exception as error:  # Network, server, and verification errors are all worth another try.
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            print(f"[RETRY] {asset['id']}: {error}", flush=True)
            time.sleep(5 * attempt)


def download_model(asset: dict, comfy: Path):
    from huggingface_hub import hf_hub_download

    target = comfy / asset["target"]
    if is_verified(target, asset):
        print(f"[EXISTS] {asset['id']}", flush=True)
        return
    print(f"[DOWNLOAD] {asset['id']}", flush=True)
    source = asset["source"]
    staging = staging_dir(asset, comfy)
    staging.mkdir(parents=True, exist_ok=True)
    downloaded = Path(hf_hub_download(
        repo_id=source["repo"], filename=source["file"], revision=source["revision"], local_dir=staging,
    ))
    if not is_verified(downloaded, asset):
        shutil.rmtree(staging)
        raise RuntimeError(f"Verification failed after download: {asset['id']}")
    os.replace(downloaded, target)
    shutil.rmtree(staging)
    print(f"[DONE] {asset['id']}", flush=True)


def install_snapshot(asset: dict, comfy: Path):
    from huggingface_hub import snapshot_download

    target = comfy / asset["target"]
    source = asset["source"]
    marker = target / ".installed.json"
    expected = {"repo": source["repo"], "revision": source["revision"]}
    if marker_matches(marker, expected):
        print(f"[EXISTS] {asset['id']}", flush=True)
        return
    print(f"[DOWNLOAD] {asset['id']}", flush=True)
    snapshot_download(
        repo_id=source["repo"], revision=source["revision"],
        allow_patterns=source["allow_patterns"], local_dir=target,
    )
    write_json(marker, expected)


def install_asset(asset: dict, comfy: Path):
    installer = install_snapshot if asset["source"]["kind"] == "snapshot" else install_model
    installer(asset, comfy)


def git_head(path: Path) -> str | None:
    if not (path / ".git").is_dir():
        return None
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, text=True, capture_output=True)
    return result.stdout.strip() if result.returncode == 0 else None


def install_node(node: dict, comfy: Path):
    target = comfy / "custom_nodes" / node["directory"]
    if git_head(target) == node["commit"]:
        print(f"[EXISTS] {node['id']}", flush=True)
        return
    if target.exists() and not (target / ".git").is_dir():
        # ComfyUI skips custom_nodes entries only when their name ends in ".disabled".
        backup = target.with_name(f"{target.name}.{time.strftime('%Y%m%d%H%M%S')}.disabled")
        print(f"[BACKUP] {target.name} -> {backup.name}", flush=True)
        target.rename(backup)
    target.mkdir(parents=True, exist_ok=True)
    run(["git", "init", "-q"], cwd=target)
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for attempt in range(1, GIT_ATTEMPTS + 1):
        try:
            run(["git", "fetch", "-q", "--depth", "1", node["repo"], node["commit"]], cwd=target, env=environment)
            break
        except subprocess.CalledProcessError:
            if attempt == GIT_ATTEMPTS:
                raise
            time.sleep(5 * attempt)
    run(["git", "checkout", "-q", "--force", "--detach", node["commit"]], cwd=target)


def write_constraints(python: Path) -> Path:
    """Pin the image's GPU packages so node requirements cannot replace them."""
    frozen = subprocess.run(
        [str(python), "-m", "pip", "freeze"], text=True, capture_output=True, check=True
    ).stdout
    pins = []
    for line in frozen.splitlines():
        name = line.split("==", 1)[0].lower().replace("_", "-")
        if "==" in line and (name in PROTECTED_PACKAGES or name.startswith("nvidia-")):
            pins.append(line)
    handle, path = tempfile.mkstemp(prefix="comfy-constraints-", suffix=".txt")
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write("\n".join(pins) + "\n")
    return Path(path)


def install_requirements(nodes: list[dict], comfy: Path, python: Path):
    pending = []
    for node in nodes:
        if node.get("skip_requirements"):
            continue  # The nodes we use work without the package's heavy optional dependencies.
        folder = comfy / "custom_nodes" / node["directory"]
        marker = folder / ".installed-requirements.json"
        expected = {"commit": node["commit"], "python": str(python)}
        if (folder / "requirements.txt").is_file() and not marker_matches(marker, expected):
            pending.append((folder / "requirements.txt", marker, expected))
    if not pending:
        return
    constraints = write_constraints(python)
    command = [
        python, "-m", "pip", "install", "--disable-pip-version-check", "--prefer-binary",
        "--timeout", "300", "--retries", "10", "--constraint", constraints,
    ]
    for requirements, _, _ in pending:
        command += ["-r", requirements]
    try:
        run(command)
    finally:
        constraints.unlink(missing_ok=True)
    for _, marker, expected in pending:
        write_json(marker, expected)


def install_package(package: dict, python: Path):
    """Install a prebuilt wheel that replaces the version shipped with the image."""
    name = package["id"]
    # The wheel must match the image's Python, torch, and CUDA, so import it to be sure it loads.
    check = (
        f"import torch, {name}, importlib.metadata as m; "
        f"assert m.version('{name}').split('+')[0] == '{package['version']}'"
    )
    if subprocess.run([str(python), "-c", check], capture_output=True).returncode == 0:
        print(f"[EXISTS] {name} {package['version']}", flush=True)
        return
    source = package["source"]
    url = f"https://huggingface.co/{source['repo']}/resolve/{source['revision']}/{urllib.parse.quote(source['file'])}"
    run([
        python, "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--force-reinstall",
        "--timeout", "300", "--retries", "10", f"{url}#sha256={package['sha256']}",
    ])
    run([python, "-c", check])


def copy_workflow(profile: dict, comfy: Path):
    source = ROOT / profile["workflow"]
    target = comfy / "user/default/workflows" / f"{profile['title']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and not filecmp.cmp(source, target, shallow=False):
        # The user may have edited and saved it in ComfyUI.
        target.rename(target.with_name(f"{target.stem} {time.strftime('%Y-%m-%d %H%M%S')}.json"))
    shutil.copyfile(source, target)


def check_gpu(python: Path):
    code = (
        "import torch; assert torch.cuda.is_available(), 'CUDA is not available'; "
        "print('GPU:', torch.cuda.get_device_name(0), '| torch', torch.__version__)"
    )
    run([python, "-c", code])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", nargs="*", metavar="PROFILE")
    parser.add_argument("--list", action="store_true", help="list the profiles that fit this machine and exit")
    args = parser.parse_args()

    available = {path.stem: load_json(path) for path in sorted((ROOT / "profiles").glob("*.json"))}
    if args.list:
        return list_profiles(available)
    if not args.profiles:
        parser.error("at least one PROFILE is required")
    unknown = sorted(set(args.profiles) - available.keys())
    if unknown:
        raise SystemExit(f"Unknown profiles: {', '.join(unknown)}. Available: {', '.join(available)}")
    selected = [available[name] for name in dict.fromkeys(args.profiles)]
    models = {asset["id"]: asset for asset in load_json(ROOT / "models.json")["assets"]}
    nodes = {node["id"]: node for node in load_json(ROOT / "nodes.json")["nodes"]}
    wanted_models = [models[key] for key in dict.fromkeys(x for p in selected for x in p["models"])]
    wanted_nodes = [nodes[key] for key in dict.fromkeys(x for p in selected for x in p["nodes"])]
    packages = {package["id"]: package for package in load_json(ROOT / "packages.json")["packages"]}
    wanted_packages = [packages[key] for key in dict.fromkeys(x for p in selected for x in p.get("packages", []))]

    comfy, python = find_comfyui(), find_comfy_python()
    print(f"ComfyUI: {comfy}\nPython:  {python}", flush=True)
    check_comfyui_version(selected, comfy)
    model_files = [asset for asset in wanted_models if asset["source"]["kind"] == "huggingface"]
    for asset in model_files:
        # Xet cannot resume a partial file, so leftovers of an interrupted run only waste disk space.
        shutil.rmtree(staging_dir(asset, comfy), ignore_errors=True)
    check_disk_space(wanted_models, comfy)
    check_gpu(python)

    with concurrent.futures.ThreadPoolExecutor(NODE_JOBS) as pool:
        list(pool.map(lambda node: install_node(node, comfy), wanted_nodes))
    configure_downloads()
    stop_progress = threading.Event()
    threading.Thread(target=report_progress, args=(model_files, comfy, stop_progress), daemon=True).start()
    # Models download while pip runs. Some models live inside node folders, so nodes come first.
    with concurrent.futures.ThreadPoolExecutor(MODEL_JOBS) as pool:
        downloads = [pool.submit(install_asset, asset, comfy) for asset in wanted_models]
        install_requirements(wanted_nodes, comfy, python)
        for package in wanted_packages:
            install_package(package, python)
        for download in concurrent.futures.as_completed(downloads):
            download.result()
    stop_progress.set()
    for profile in selected:
        copy_workflow(profile, comfy)
    print("Installed: " + ", ".join(dict.fromkeys(args.profiles)), flush=True)


if __name__ == "__main__":
    main()
