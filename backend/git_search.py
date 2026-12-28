import hashlib
import os
import subprocess
import time
from pathlib import Path
from threading import Lock

from fin_agents.reader import SUFFIXES, read_file


CACHE = Path("~/.fin_agents/git").expanduser()
REFRESH_SECONDS = 600
lock = Lock()
updated = {}


def git(folder, *arguments):
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(["git", "-C", str(folder), *arguments], capture_output=True, text=True,
                            timeout=180, env=environment, check=True)
    return result.stdout


def repository(address):
    local = Path(address).expanduser()
    if local.is_dir():
        return local
    CACHE.mkdir(parents=True, exist_ok=True)
    folder = CACHE / hashlib.sha256(address.encode()).hexdigest()[:16]
    if time.time() - updated.get(address, 0) < REFRESH_SECONDS:
        return folder
    if folder.exists():
        git(folder, "pull", "--ff-only")
    else:
        git(CACHE, "clone", "--depth", "1", "--", address, folder.name)
    updated[address] = time.time()
    return folder


def search(kind, names):
    found = []
    errors = []
    addresses = [item.strip() for item in os.getenv("FIN_GIT_REPOS", "").split(",") if item.strip()]
    if not names:
        return found, errors
    with lock:
        for number, address in enumerate(addresses, 1):
            try:
                folder = repository(address)
                paths = git(folder, "ls-files", "-z").split("\0")
            except (subprocess.SubprocessError, OSError) as error:
                errors.append(f"Репозиторий {number} недоступен, {type(error).__name__}")
                continue
            for name in paths:
                path = folder / name
                if path.suffix.lower() not in SUFFIXES or path.is_symlink() or not path.is_file():
                    continue
                try:
                    document = read_file(name, path.read_bytes())
                except (ValueError, OSError):
                    continue
                text = document["text"].casefold()
                if document["kind"] == kind and any(item in text for item in names):
                    found.append({"id": "", "name": name, "text": document["text"]})
    return found, errors
