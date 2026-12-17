"""
Собирает zip-дистрибутив без venv, кэша IDE, секретов и локальных данных.
Запуск: python pack_release.py
"""
from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / f"canopy-release-{datetime.now(timezone.utc).strftime('%Y%m%d')}.zip"

SKIP_DIR_NAMES = {".venv", ".git", "__pycache__", ".idea", ".mypy_cache", "agent-transcripts"}
SKIP_PATH_PARTS = {"wallet_secrets"}
# Локальные данные: кошельки, прокси, логи — не кладём в общий архив.
SKIP_TOP_LEVEL_DIRS = {"data"}
SKIP_FILE_NAMES = {"wallets.json", "canopy_tasks.db", "pack_release.py"}
SKIP_SUFFIXES = {".pyc", ".pyo"}

SETUP_TXT = """Canopy — запуск у друга
========================

Windows (PowerShell или cmd)
----------------------------
1. Распакуйте архив в удобную папку и откройте терминал внутри неё.

2. Создайте виртуальное окружение и установите зависимости:

   python -m venv .venv
   .venv\\Scripts\\activate
   pip install --upgrade pip
   pip install -r requirements.txt

3. Скопируйте пример кошельков и настройте под себя:

   copy wallets.example.json wallets.json

4. Отредактируйте config.py (токены, прокси, флаги модулей).

5. Создайте папку data и при необходимости положите туда proxies.txt,
   wallets.txt и т.д. (как в вашей конфигурации).

6. Запуск:

   python main.py

   Либо после активации venv: python main.py


Linux / macOS
-------------
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   cp wallets.example.json wallets.json
   mkdir -p data
   python main.py


Папку data/ и файлы кошельков не пересылайте посторонним.
"""


def skip_path(rel: Path) -> bool:
    if any(p in SKIP_DIR_NAMES for p in rel.parts):
        return True
    if rel.parts and rel.parts[0] in SKIP_TOP_LEVEL_DIRS:
        return True
    if any(p in SKIP_PATH_PARTS for p in rel.parts):
        return True
    if rel.name in SKIP_FILE_NAMES:
        return True
    if rel.name.startswith("tmp_chunk") and rel.suffix.lower() == ".js":
        return True
    if rel.suffix.lower() in SKIP_SUFFIXES:
        return True
    return False


def collect_files() -> list[Path]:
    out: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if skip_path(rel):
            continue
        out.append(path)
    return sorted(out)


def main() -> None:
    files = collect_files()
    if not files:
        raise SystemExit("Нет файлов для упаковки.")

    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SETUP.txt", SETUP_TXT.encode("utf-8"))
        for path in files:
            arc = path.relative_to(ROOT).as_posix()
            zf.write(path, arcname=f"canopy/{arc}")

    print(f"OK: {OUT} ({len(files)} файлов + SETUP.txt)")


if __name__ == "__main__":
    main()
