"""Speech model catalogue, organisation policy, and model installation.

Plume ships one model inside the installer (Whisper Small, OpenVINO FP16) and
works with nothing else. Every other model in `models_catalog.json` is
optional and is only ever fetched when the user clicks "Télécharger" -- never
at startup, never in the background.

What keeps this compatible with an offline-only deployment:

- **Policy.** An administrator can turn downloads off, point them at an
  internal mirror, or restrict the list of models, from a place a standard
  user cannot write to: the `HKLM\\SOFTWARE\\Policies\\Plume` registry key
  (GPO) or `%ProgramData%\\Plume\\policy.json`. See docs/SECURITY.md.
- **Pinning.** Every model is pinned to a repository commit, with the size of
  every file and the SHA-256 of every weight blob recorded in the catalogue.
  A download that does not match byte for byte is discarded.
- **Import.** The same verification lets a model be installed from a folder
  (a network share prepared by IT), with no network access at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config import config_dir, debug_log

CATALOG_FILE = "models_catalog.json"
BUNDLED_ID = "ov-small-fp16-bundled"
DEFAULT_DOWNLOAD_BASE = "https://huggingface.co"
MARKER = ".plume-model.json"
CHUNK = 1 << 20


# --- catalogue ---------------------------------------------------------------
def _resource_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))))


_catalog_cache: list[dict] | None = None


def catalog() -> list[dict]:
    global _catalog_cache
    if _catalog_cache is None:
        try:
            data = json.loads((_resource_dir() / CATALOG_FILE).read_text(encoding="utf-8"))
            _catalog_cache = list(data.get("models") or [])
        except Exception as exc:  # noqa: BLE001
            debug_log(f"model catalogue unreadable: {type(exc).__name__}: {exc}")
            _catalog_cache = []
        if not any(m.get("id") == BUNDLED_ID for m in _catalog_cache):
            _catalog_cache.insert(0, {
                "id": BUNDLED_ID, "name": "Whisper Small", "engine": "openvino",
                "precision": "fp16", "family": "small", "multilingual": True,
                "speed": 4, "accuracy": 3, "size_mb": 493, "bundled": True,
                "path": r"models\openvino\whisper-small",
            })
    return _catalog_cache


def get(model_id: str) -> dict | None:
    return next((m for m in catalog() if m.get("id") == model_id), None)


# --- policy ------------------------------------------------------------------
@dataclass
class Policy:
    allow_downloads: bool = True
    download_base: str = DEFAULT_DOWNLOAD_BASE
    allowed_models: list[str] | None = None   # None = whole catalogue
    import_dir: str = ""                       # suggested folder for "Importer"
    source: str = ""                           # where the policy came from, for the UI

    @property
    def managed(self) -> bool:
        return bool(self.source)

    def allows(self, model_id: str) -> bool:
        if model_id == BUNDLED_ID:
            return True
        return self.allowed_models is None or model_id in self.allowed_models


def _policy_from_registry() -> dict:
    if sys.platform != "win32":
        return {}
    try:
        import winreg
    except Exception:
        return {}
    out: dict = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\Plume") as key:
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                out[name] = value
                i += 1
    except OSError:
        return {}
    return out


def _policy_from_file() -> dict:
    base = os.environ.get("PROGRAMDATA")
    if not base:
        return {}
    path = Path(base) / "Plume" / "policy.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        # A policy the admin meant to apply but that does not parse must not
        # silently become "everything allowed".
        debug_log(f"policy.json unreadable, downloads disabled: {type(exc).__name__}: {exc}")
        return {"AllowModelDownloads": 0, "__source": str(path)}


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "oui")
    return bool(value)


def load_policy() -> Policy:
    """The registry (GPO) wins over the file; absent keys keep the defaults."""
    raw, source = _policy_from_registry(), r"HKLM\SOFTWARE\Policies\Plume"
    if not raw:
        raw = _policy_from_file()
        source = raw.pop("__source", None) or (
            str(Path(os.environ.get("PROGRAMDATA", "")) / "Plume" / "policy.json") if raw else "")
    policy = Policy(source=source if raw else "")
    if "AllowModelDownloads" in raw:
        policy.allow_downloads = _truthy(raw["AllowModelDownloads"])
    if raw.get("ModelDownloadBaseUrl"):
        policy.download_base = str(raw["ModelDownloadBaseUrl"]).rstrip("/")
    allowed = raw.get("AllowedModels")
    if allowed:
        if isinstance(allowed, str):
            allowed = [a.strip() for a in allowed.replace(";", ",").split(",")]
        policy.allowed_models = [str(a) for a in allowed if str(a).strip()]
    if raw.get("ModelImportDir"):
        policy.import_dir = str(raw["ModelImportDir"])
    return policy


# --- local store ---------------------------------------------------------------
def models_dir() -> Path:
    """Downloaded models live per user, outside the roaming profile: they
    weigh up to 3 GB each and must not be synced around by roaming profiles."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.expanduser("~")
        path = Path(base) / "Plume" / "models"
    else:
        path = config_dir() / "models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def install_path(model_id: str) -> Path:
    return models_dir() / model_id


def is_installed(model_id: str) -> bool:
    model = get(model_id)
    if model is None:
        return False
    if model.get("bundled"):
        return True
    return (install_path(model_id) / MARKER).exists()


def installed_ids() -> list[str]:
    return [m["id"] for m in catalog() if is_installed(m["id"])]


def delete(model_id: str) -> None:
    model = get(model_id)
    if model is None or model.get("bundled"):
        raise ValueError("Ce modèle ne peut pas être supprimé.")
    path = install_path(model_id)
    if path.exists():
        shutil.rmtree(path)


def _sha256(path: Path, cancel: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            if cancel is not None and cancel.is_set():
                raise InterruptedError
            digest.update(chunk)
    return digest.hexdigest()


def verify_file(path: Path, spec: dict, cancel: threading.Event | None = None) -> str | None:
    """None if `path` is exactly the file the catalogue describes, else why not."""
    if not path.is_file():
        return f"{spec['path']} manquant"
    size = path.stat().st_size
    if spec.get("size") and size != spec["size"]:
        return f"{spec['path']} : taille {size} au lieu de {spec['size']}"
    if spec.get("sha256") and _sha256(path, cancel) != spec["sha256"]:
        return f"{spec['path']} : empreinte SHA-256 différente"
    return None


def _finalise(model: dict, staging: Path) -> None:
    (staging / MARKER).write_text(json.dumps({
        "id": model["id"], "repo": model.get("repo"), "revision": model.get("revision"),
        "installed_at": int(time.time()),
    }), encoding="utf-8")
    target = install_path(model["id"])
    if target.exists():
        shutil.rmtree(target)
    staging.replace(target)


# --- download ------------------------------------------------------------------
@dataclass
class Job:
    model_id: str
    total: int
    done: int = 0
    state: str = "running"      # running | verifying | done | error | cancelled
    error: str = ""
    cancel: threading.Event = field(default_factory=threading.Event)

    def to_dict(self) -> dict:
        return {"id": self.model_id, "total": self.total, "done": self.done,
                "state": self.state, "error": self.error}


class Installer:
    """Runs at most one download at a time, on a background thread."""

    def __init__(self, on_progress: Callable[[dict], None] | None = None) -> None:
        self.on_progress = on_progress or (lambda _job: None)
        self.job: Job | None = None
        self._lock = threading.Lock()

    def _emit(self, job: Job) -> None:
        try:
            self.on_progress(job.to_dict())
        except Exception:
            pass

    def start(self, model_id: str, policy: Policy) -> dict:
        model = get(model_id)
        if model is None:
            return {"ok": False, "error": "Modèle inconnu."}
        if model.get("bundled") or is_installed(model_id):
            return {"ok": False, "error": "Ce modèle est déjà installé."}
        if not policy.allow_downloads:
            return {"ok": False, "error": "Téléchargements désactivés par votre organisation. "
                                          "Utilisez « Importer un dossier »."}
        if not policy.allows(model_id):
            return {"ok": False, "error": "Modèle non autorisé par votre organisation."}
        with self._lock:
            if self.job is not None and self.job.state in ("running", "verifying"):
                return {"ok": False, "error": "Un téléchargement est déjà en cours."}
            job = Job(model_id, sum(int(f.get("size") or 0) for f in model["files"]))
            self.job = job
        threading.Thread(target=self._run, args=(job, model, policy.download_base),
                         daemon=True).start()
        return {"ok": True, "job": job.to_dict()}

    def cancel(self) -> None:
        job = self.job
        if job is not None:
            job.cancel.set()

    def _run(self, job: Job, model: dict, base: str) -> None:
        import requests

        staging = models_dir() / ".partial" / model["id"]
        staging.mkdir(parents=True, exist_ok=True)
        debug_log(f"model download start: {model['id']} from {base}/{model['repo']}@{model['revision'][:10]}")
        try:
            last_emit = 0.0
            for spec in model["files"]:
                dest = staging / spec["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                have = dest.stat().st_size if dest.exists() else 0
                if spec.get("size") and have == spec["size"]:
                    if verify_file(dest, spec, job.cancel) is None:
                        job.done += have
                        continue
                    dest.unlink()
                    have = 0
                elif spec.get("size") and have > spec["size"]:
                    dest.unlink()
                    have = 0
                url = f"{base}/{model['repo']}/resolve/{model['revision']}/{spec['path']}"
                headers = {"Range": f"bytes={have}-"} if have else {}
                with requests.get(url, headers=headers, stream=True, timeout=(15, 60)) as resp:
                    if resp.status_code == 200 and have:
                        have = 0          # server ignored the Range: start over
                    elif resp.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {resp.status_code} sur {spec['path']}")
                    job.done += have
                    with dest.open("ab" if have else "wb") as fh:
                        for chunk in resp.iter_content(CHUNK):
                            if job.cancel.is_set():
                                raise InterruptedError
                            fh.write(chunk)
                            job.done += len(chunk)
                            now = time.monotonic()
                            if now - last_emit > 0.25:
                                last_emit = now
                                self._emit(job)
            job.state = "verifying"
            self._emit(job)
            for spec in model["files"]:
                problem = verify_file(staging / spec["path"], spec, job.cancel)
                if problem:
                    # Corrupt or tampered: drop the file so a retry re-fetches it.
                    (staging / spec["path"]).unlink(missing_ok=True)
                    raise RuntimeError(f"Vérification échouée — {problem}")
            _finalise(model, staging)
            job.state, job.done = "done", job.total
            debug_log(f"model download done: {model['id']}")
        except InterruptedError:
            job.state = "cancelled"
            debug_log(f"model download cancelled: {model['id']}")
        except Exception as exc:  # noqa: BLE001
            job.state, job.error = "error", str(exc)
            debug_log(f"model download FAILED: {model['id']}: {type(exc).__name__}: {exc}")
        self._emit(job)


# --- import from a folder ----------------------------------------------------------
def _candidate_dirs(folder: Path) -> list[Path]:
    """The folder itself and its direct subfolders: an IT share typically holds
    one subfolder per model, named after the repository."""
    dirs = [folder]
    try:
        dirs += sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        pass
    return dirs


def match_folder(folder: Path) -> dict | None:
    """The catalogue model whose file set `folder` holds, by name and size."""
    for model in catalog():
        if model.get("bundled"):
            continue
        if all((folder / f["path"]).is_file()
               and (not f.get("size") or (folder / f["path"]).stat().st_size == f["size"])
               for f in model["files"]):
            return model
    return None


def import_folder(folder: str, policy: Policy) -> dict:
    """Install every catalogue model found in `folder` (or one level below),
    after checking each file against the catalogue's sizes and SHA-256."""
    root = Path(folder)
    if not root.is_dir():
        return {"ok": False, "error": "Dossier introuvable."}
    imported, refused = [], []
    for candidate in _candidate_dirs(root):
        model = match_folder(candidate)
        if model is None or model["id"] in imported:
            continue
        if not policy.allows(model["id"]):
            refused.append(f"{model['name']} : non autorisé par votre organisation")
            continue
        staging = models_dir() / ".partial" / model["id"]
        if staging.exists():
            shutil.rmtree(staging)
        try:
            for spec in model["files"]:
                problem = verify_file(candidate / spec["path"], spec)
                if problem:
                    raise RuntimeError(problem)
                dest = staging / spec["path"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate / spec["path"], dest)
            _finalise(model, staging)
            imported.append(model["id"])
            debug_log(f"model imported: {model['id']} from {candidate}")
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            refused.append(f"{model['name']} : {exc}")
    if not imported and not refused:
        return {"ok": False, "error": "Aucun modèle du catalogue reconnu dans ce dossier."}
    return {"ok": bool(imported), "imported": imported, "refused": refused,
            "error": "; ".join(refused) if not imported else ""}
