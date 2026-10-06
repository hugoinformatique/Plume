"""Regenerate models_catalog.json from Hugging Face.

    python scripts/build_model_catalog.py

Run by a maintainer, never by the app. It pins every model to the commit it
was reviewed at and records the size of every file and the SHA-256 of every
LFS blob (the weights), so the app downloads exactly these bytes and refuses
anything else -- a repo rewritten upstream cannot change what Plume installs.

Only the catalogue's *descriptive* fields are hand-written below (family
ratings, languages); everything that identifies bytes comes from the API.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

API = "https://huggingface.co/api/models"
OUT = Path(__file__).resolve().parent.parent / "models_catalog.json"
SKIP = {".gitattributes", "README.md"}

# family -> (display name, speed 1-5, accuracy 1-5, multilingual)
FAMILIES = {
    "tiny": ("Whisper Tiny", 5, 1, True),
    "base": ("Whisper Base", 5, 2, True),
    "small": ("Whisper Small", 4, 3, True),
    "medium": ("Whisper Medium", 2, 4, True),
    "large-v1": ("Whisper Large v1", 1, 4, True),
    "large-v2": ("Whisper Large v2", 1, 5, True),
    "large-v3": ("Whisper Large v3", 1, 5, True),
    "large-v3-turbo": ("Whisper Large v3 Turbo", 3, 5, True),
    # Distil-Whisper large checkpoints were distilled on English only.
    "distil-large-v2": ("Distil-Whisper Large v2", 3, 4, False),
    "distil-large-v3": ("Distil-Whisper Large v3", 3, 4, False),
    "distil-medium": ("Distil-Whisper Medium", 4, 3, False),
    "distil-small": ("Distil-Whisper Small", 5, 2, False),
}

PRECISION_NOTE = {
    "fp16": "Pleine précision, idéale pour l'iGPU Intel.",
    "int8": "Quantifié 8 bits : moitié moins lourd, précision quasi identique.",
    "int4": "Quantifié 4 bits : le plus léger, légère perte de précision.",
}

# The model the installer bundles: listed so the UI can show it, never downloaded.
BUNDLED = {
    "id": "ov-small-fp16-bundled",
    "name": "Whisper Small",
    "engine": "openvino",
    "precision": "fp16",
    "family": "small",
    "multilingual": True,
    "speed": 4,
    "accuracy": 3,
    "size_mb": 493,
    "bundled": True,
    "path": r"models\openvino\whisper-small",
    "note": "Inclus dans l'installeur. Fonctionne sans aucun téléchargement.",
}


def fetch(url: str):
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def list_repos() -> list[str]:
    repos = [m["id"] for m in fetch(f"{API}?author=OpenVINO&search=whisper&limit=200")]
    repos += [m["id"] for m in fetch(f"{API}?author=Systran&search=whisper&limit=200")]
    repos.append("mobiuslabsgmbh/faster-whisper-large-v3-turbo")
    return repos


def describe(repo: str) -> dict | None:
    name = repo.split("/", 1)[1]
    if repo.startswith("OpenVINO/"):
        m = re.fullmatch(r"(distil-)?whisper-([a-z0-9.-]+?)(\.en)?-(fp16|int8|int4)-ov", name)
        if not m:
            return None
        distil, size, en, precision = m.groups()
        engine = "openvino"
    else:
        m = re.fullmatch(r"faster-(distil-)?whisper-([a-z0-9.-]+?)(\.en)?", name)
        if not m:
            return None
        distil, size, en = m.groups()
        precision = "fp16"
        engine = "faster-whisper"
    family = f"distil-{size}" if distil else size
    if family not in FAMILIES:
        return None
    label, speed, accuracy, multilingual = FAMILIES[family]
    multilingual = multilingual and not en
    info = fetch(f"{API}/{repo}")
    tree = fetch(f"{API}/{repo}/tree/{info['sha']}")
    files = []
    for item in tree:
        if item["type"] != "file" or item["path"] in SKIP:
            continue
        entry = {"path": item["path"], "size": int(item.get("size") or 0)}
        lfs = item.get("lfs") or {}
        if lfs.get("oid"):
            entry["sha256"] = lfs["oid"]
        files.append(entry)
    engine_tag = "ov" if engine == "openvino" else "fw"
    model_id = f"{engine_tag}-{family}{'-en' if en else ''}-{precision}"
    note = PRECISION_NOTE[precision] if engine == "openvino" else \
        "Moteur CPU (faster-whisper), quantifié en int8 au chargement."
    return {
        "id": model_id,
        "name": label + (" (anglais)" if en else ""),
        "engine": engine,
        "precision": precision,
        "family": family,
        "multilingual": multilingual,
        "speed": speed,
        "accuracy": accuracy,
        "size_mb": round(sum(f["size"] for f in files) / 1e6),
        "repo": repo,
        "revision": info["sha"],
        "files": files,
        "note": note,
    }


def main() -> int:
    repos = list_repos()
    with ThreadPoolExecutor(8) as pool:
        models = [m for m in pool.map(describe, repos) if m]
    order = list(FAMILIES)
    models.sort(key=lambda m: (m["engine"] != "openvino", order.index(m["family"]),
                               not m["multilingual"], m["precision"]))
    ids = [m["id"] for m in models]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        print(f"duplicate ids: {sorted(dupes)}", file=sys.stderr)
        return 1
    OUT.write_text(json.dumps({"version": 1, "models": [BUNDLED] + models},
                              ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(models) + 1} models -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
