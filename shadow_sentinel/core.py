#!/usr/bin/env python3
# ==============================================================================
# SPDX-License-Identifier: CC-BY-SA-3.0
#
# Shadow Sentinel - Autonomous OS-Level Revision & Backup Guard
#
# Copyright (c) 2026 automatician (Torsten Frieser), Germany / Saxony / Zittau.
# All rights reserved.
#
# Licensed under the Creative Commons Attribution-ShareAlike 3.0 Germany
# (CC BY-SA 3.0 DE). You may redistribute and modify this software under the
# terms of the CC BY-SA 3.0 license.
# ==============================================================================

"""
Shadow Sentinel Core Engine v2.1.1
Multi-Tenant Path Hashing, Immutable IDs & Column-Aligned Interactive Explorer
"""

import os
import sys
import time
import json
import stat
import fcntl
import shutil
import hashlib
import difflib
import ctypes
import struct
import select
import signal
import re
import fnmatch
import tempfile
import subprocess
import urllib.request
from contextlib import contextmanager

try:
    import termios
    import tty
    HAS_TERMIOS = True
except ImportError:
    HAS_TERMIOS = False

__version__   = "2.1.1"
__author__    = "automatician (Torsten Frieser)"
__copyright__ = "Copyright (c) 2026 automatician (Torsten Frieser), Germany / Saxony / Zittau"
__license__   = "CC-BY-SA-3.0"

CLR_RESET    = "\033[0m"
CLR_ICE      = "\033[38;5;195m"
CLR_LUM_BLUE = "\033[38;5;33m"
CLR_CYAN     = "\033[38;5;33m"
CLR_YELLOW   = "\033[38;5;220m"
CLR_GREEN    = "\033[38;5;82m"
CLR_GRAY     = "\033[38;5;244m"
CLR_DIM      = "\033[2m"

def get_storage_dirs():
    env_dir = (os.getenv("SENTINEL_STORAGE_DIR") or "").strip()
    if env_dir:
        base = os.path.abspath(os.path.expanduser(env_dir))
    else:
        cfg_file = "/etc/shadow-sentinel/config.json" if os.geteuid() == 0 else os.path.expanduser("~/.config/shadow-sentinel/config.json")
        custom_base = None
        if os.path.exists(cfg_file):
            try:
                with open(cfg_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and data.get("storage_dir"):
                        custom_base = str(data["storage_dir"]).strip()
            except Exception:
                pass

        if custom_base:
            base = os.path.abspath(os.path.expanduser(custom_base))
        elif os.geteuid() == 0:
            base = "/var/lib/shadow-sentinel"
        else:
            base = os.path.expanduser("~/.local/share/shadow-sentinel")

    backup_dir = os.path.join(base, "backups")
    vault_dir  = os.path.join(base, ".shadow_vault")
    index_file = os.path.join(backup_dir, "sentinel_index.json")
    return base, backup_dir, vault_dir, index_file

CENTRAL_BASE, BACKUP_DIR, VAULT_DIR, INDEX_FILE = get_storage_dirs()
INDEX_LOCK_FILE = os.path.join(BACKUP_DIR, ".sentinel_index.lock")
DIR_MAP_FILE    = os.path.join(BACKUP_DIR, "sentinel_dir_map.json")
META_FILE       = os.path.join(BACKUP_DIR, "sentinel_meta.json")
PROTECTED_BACKUP_FILES = {
    "sentinel_index.json",
    "sentinel_dir_map.json",
    "sentinel_meta.json",
    ".sentinel_index.lock",
}

MAX_COPIES_PER_TIER  = 10
MAX_ALLOWED_TIERS    = 128
DEFAULT_START_TIER   = 1
DEFAULT_END_TIER     = 4
DEFAULT_MAX_FILE_MB  = 5
MAX_LOG_AGE_DAYS     = 30
MAX_BACKUP_DIR_MB    = 500
PRUNE_INTERVAL_SEC   = 21600
CAP_CHECK_INTERVAL_SEC = 300
COOLDOWN_SEC         = 3.0

try:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.makedirs(VAULT_DIR, exist_ok=True)
except OSError:
    pass

libc = ctypes.CDLL("libc.so.6", use_errno=True)

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM  = 0x00000040
IN_MOVED_TO    = 0x00000080
IN_CREATE      = 0x00000100
IN_DELETE      = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF   = 0x00000800
IN_IGNORED     = 0x00008000
IN_ISDIR       = 0x40000000

EVENT_MASK = IN_CLOSE_WRITE | IN_DELETE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE_SELF | IN_MOVE_SELF

running = True
last_signal = None
last_prune_ts = 0
pending_writes = {}
marker_targets = {}
tier_last_snapshot = {}

def _install_safe_excepthook():
    """Verhindert Ubuntu-apport_python_hook-Crashes (os.stat(binary) FileNotFoundError bei 'python3 -m')."""
    cur_hook = getattr(sys, "excepthook", None)
    if cur_hook is None or cur_hook is sys.__excepthook__:
        return
    hook_mod = getattr(cur_hook, "__module__", "") or ""
    hook_name = getattr(cur_hook, "__name__", "") or ""
    if hook_mod == "apport_python_hook" or hook_name == "partial_apport_excepthook":
        binary_broken = False
        try:
            for cell in (getattr(cur_hook, "__closure__", None) or ()):
                val = cell.cell_contents
                if isinstance(val, str) and (
                    val in ("-m", "-c")
                    or val.endswith("/-m")
                    or val.endswith("/-c")
                    or not os.path.exists(val)
                ):
                    binary_broken = True
                    break
        except Exception:
            binary_broken = True
        if binary_broken:
            sys.excepthook = sys.__excepthook__
            return

        def _safe_apport_wrapper(exc_type, exc_obj, exc_tb):
            try:
                return cur_hook(exc_type, exc_obj, exc_tb)
            except Exception:
                return sys.__excepthook__(exc_type, exc_obj, exc_tb)

        sys.excepthook = _safe_apport_wrapper

def get_path_hash(abs_path: str) -> str:
    """Erzeugt einen eindeutigen 6-stelligen Hash des Verzeichnispfades."""
    dir_path = os.path.dirname(os.path.abspath(abs_path))
    return hashlib.sha256(dir_path.encode("utf-8")).hexdigest()[:6]

def get_dir_hash(dir_path: str) -> str:
    """Erzeugt einen eindeutigen 6-stelligen Hash für ein Verzeichnis."""
    clean_dir = os.path.abspath(dir_path)
    return hashlib.sha256(clean_dir.encode("utf-8")).hexdigest()[:6]

def is_under_root(path: str, root: str) -> bool:
    """Exakter Verzeichnis-Prefix-Check ohne Teilnamen-Kollisionen."""
    if not path or not root:
        return False
    if path.startswith("<UNRESOLVED:"):
        return False
    p = os.path.abspath(path)
    r = os.path.abspath(root)
    return p == r or p.startswith(r + os.sep)

def is_regular_file(path: str) -> bool:
    """True nur für echte reguläre Dateien (ignoriert Symlinks, FIFOs, Sockets, Verzeichnisse)."""
    try:
        st = os.lstat(path)
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False

def is_binary_file(path: str) -> bool:
    """Erkennt Binärdateien anhand von Null-Bytes in den ersten 8 KB."""
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True

def atomic_write_json(path: str, data):
    """Schreibt JSON atomar per Temp-Datei + fsync + os.replace."""
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target_dir,
            prefix=".tmp_sentinel_", suffix=".json", delete=False
        ) as tf:
            tmp_path = tf.name
            json.dump(data, tf, indent=2, ensure_ascii=False)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

def atomic_copy_file(src: str, dst: str, preserve_dst_mode: bool = False, touch_mtime: bool = False):
    """Kopiert eine Datei atomar über eine Temp-Datei im Zielverzeichnis."""
    dst_dir = os.path.dirname(os.path.abspath(dst))
    os.makedirs(dst_dir, exist_ok=True)
    existing_mode = None
    if preserve_dst_mode and os.path.exists(dst) and not os.path.islink(dst):
        try:
            existing_mode = stat.S_IMODE(os.stat(dst).st_mode)
        except OSError:
            existing_mode = None

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=dst_dir, prefix=".tmp_sentinel_", delete=False
        ) as tf:
            tmp_path = tf.name
            with open(src, "rb") as sf:
                shutil.copyfileobj(sf, tf, length=65536)
            tf.flush()
            os.fsync(tf.fileno())
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        else:
            try:
                shutil.copymode(src, tmp_path)
            except OSError:
                pass
        if not touch_mtime:
            try:
                st = os.stat(src)
                os.utime(tmp_path, (st.st_atime, st.st_mtime))
            except OSError:
                pass
        else:
            os.utime(tmp_path, None)
        os.replace(tmp_path, dst)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

@contextmanager
def index_lock():
    """Exklusives Prozess-Lock für alle Index-, Meta- und Dir-Map-Zugriffe."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    fd = os.open(INDEX_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def get_file_type_icon(filename: str) -> str:
    fname = filename.lower()
    base = os.path.basename(fname)
    if fname.endswith(('.py', '.pyw')):
        return '🐍'
    if fname.endswith(('.sh', '.bash', '.zsh')):
        return '🐚'
    if fname.endswith('.md'):
        return '📚'
    if fname.endswith(('.txt', '.rst', '.csv')):
        return '📝'
    if fname.endswith(('.db', '.sqlite', '.sqlite3', '.sql', '.db-wal', '.db-shm')):
        return '🗄️'
    if base == '.env' or base.startswith('.env.') or fname.endswith(('.json', '.yaml', '.yml', '.toml', '.conf', '.cfg', '.ini', '.env', '.xml')):
        return '⚙️'
    if fname.endswith(('.log', '.out', '.err')):
        return '📋'
    return '📄'

def signal_handler(sig, frame):
    global running, last_signal
    last_signal = sig
    running = False

def is_sentinel_internal(path: str) -> bool:
    abs_p = os.path.abspath(path)
    user_cfg_dir = os.path.abspath(os.path.expanduser("~/.config/shadow-sentinel"))
    for internal_dir in (BACKUP_DIR, VAULT_DIR, "/etc/shadow-sentinel", user_cfg_dir):
        if abs_p == internal_dir or abs_p.startswith(internal_dir + os.sep):
            return True
    return False

def get_tier_interval(tier_k: int) -> int:
    if tier_k < 1:
        tier_k = 1
    if tier_k > MAX_ALLOWED_TIERS:
        tier_k = MAX_ALLOWED_TIERS
    return 3 * (10 ** (tier_k - 1))

def get_tier_retention_days(tier_num: int) -> int:
    if tier_num <= 4:
        return 14
    elif tier_num <= 9:
        return 60
    else:
        return 365

def _find_marker_files() -> list:
    cmd = [
        "find", "/",
        "(", "-path", "/proc", "-o", "-path", "/sys", "-o", "-path", "/dev", "-o", "-path", "/run", ")",
        "-prune", "-o",
        "(", "-name", "sentinel_marker", "-o", "-name", ".sentinel_marker", ")",
        "-type", "f", "-print",
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        return [l.strip() for l in res.stdout.splitlines() if l.strip()]
    except Exception:
        return []

def parse_marker_file(mpath: str) -> tuple:
    size_mb = DEFAULT_MAX_FILE_MB
    start_tier = DEFAULT_START_TIER
    end_tier = DEFAULT_END_TIER
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            content = f.read().strip()

        if not content:
            return size_mb, start_tier, end_tier

        parts = re.split(r"[\s,]+", content)
        if len(parts) >= 1 and parts[0]:
            p1 = int(float(parts[0]))
            if p1 > 0:
                size_mb = p1

        if len(parts) == 2 and parts[1]:
            p2 = int(parts[1])
            if 1 <= p2 <= MAX_ALLOWED_TIERS:
                start_tier = 1
                end_tier = p2
        elif len(parts) >= 3:
            p_start = int(parts[1])
            p_end = int(parts[2])
            if 1 <= p_start <= MAX_ALLOWED_TIERS:
                start_tier = p_start
            if 1 <= p_end <= MAX_ALLOWED_TIERS:
                end_tier = p_end
            if start_tier > end_tier:
                start_tier, end_tier = end_tier, start_tier
    except Exception:
        pass
    return size_mb, start_tier, end_tier

def check_and_upgrade_markers():
    if not sys.stdin.isatty():
        return
    m_list = _find_marker_files()

    for mp in m_list:
        if is_sentinel_internal(mp) or not os.path.isfile(mp):
            continue
        try:
            with open(mp, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            parts = re.split(r"[\s,]+", raw) if raw else []
            if len(parts) < 3:
                cur_mb, cur_start, cur_end = parse_marker_file(mp)
                target_str = f"{cur_mb} {cur_start} {cur_end}"
                print(f"\n{CLR_YELLOW}[MIGRATION HINWEIS]{CLR_RESET} Marker in {CLR_ICE}{mp}{CLR_RESET} hat altes Format ({raw or 'leer'}).")
                try:
                    ans = input(f"Auf v2.x Standard '{target_str}' aktualisieren? [Y/n]: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return
                if ans in ("", "y", "ja", "yes"):
                    try:
                        with open(mp, "w", encoding="utf-8") as f:
                            f.write(f"{target_str}\n")
                        print(f"{CLR_GREEN}✓ Marker aktualisiert:{CLR_RESET} {cur_mb} MB | Tiers T{cur_start}..T{cur_end}")
                    except OSError as e:
                        print(f"{CLR_YELLOW}[WARN] Marker konnte nicht aktualisiert werden ({mp}): {e}{CLR_RESET}")
        except Exception:
            pass

def resolve_bak_path(bak_file: str) -> str:
    return os.path.join(BACKUP_DIR, bak_file)

PATTERN_BAK_HASH = re.compile(r"^(.*?)\.([a-f0-9]{6})\.(T\d+)\.(\d{8}_\d{6})\.(bak|deleted\.bak)$")
PATTERN_BAK_TIER = re.compile(r"^(.*?)\.(T\d+)\.(\d{8}_\d{6})\.(bak|deleted\.bak)$")
PATTERN_BAK_LEG  = re.compile(r"^(.*?)\.(\d{8}_\d{6})\.(bak|deleted\.bak)$")
PATTERN_DIFF_HDR = re.compile(r"^=== AUTO-DIFF \(T\d+\): (\/.+?) ===$")

def _load_meta_unlocked() -> dict:
    if os.path.exists(META_FILE):
        try:
            with open(META_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"last_id": 0}

def _save_meta_unlocked(meta: dict):
    try:
        atomic_write_json(META_FILE, meta)
    except Exception as e:
        print(f"[SENTINEL-META-ERR] {e}")

def _load_dir_map_unlocked() -> dict:
    if os.path.exists(DIR_MAP_FILE):
        try:
            with open(DIR_MAP_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}

def _save_dir_map_unlocked(dmap: dict):
    try:
        atomic_write_json(DIR_MAP_FILE, dmap)
    except Exception as e:
        print(f"[SENTINEL-DIRMAP-ERR] {e}")

def _register_dir_in_map_unlocked(dir_path: str, dmap: dict) -> bool:
    clean_dir = os.path.abspath(dir_path)
    ph = get_dir_hash(clean_dir)
    cur = dmap.get(ph, [])
    if isinstance(cur, str):
        cur = [cur]
    if clean_dir not in cur:
        cur.append(clean_dir)
        dmap[ph] = cur
        return True
    return False

def register_dir_hash(abs_path: str, is_dir: bool = False):
    dir_path = os.path.abspath(abs_path) if is_dir else os.path.dirname(os.path.abspath(abs_path))
    with index_lock():
        dmap = _load_dir_map_unlocked()
        if _register_dir_in_map_unlocked(dir_path, dmap):
            _save_dir_map_unlocked(dmap)

def extract_path_from_diff(diff_file: str) -> str:
    if not diff_file:
        return ""
    diff_path = os.path.join(BACKUP_DIR, diff_file)
    if not os.path.isfile(diff_path):
        return ""
    try:
        with open(diff_path, "r", encoding="utf-8", errors="replace") as f:
            first_line = f.readline().strip()
        m = PATTERN_DIFF_HDR.match(first_line)
        if m:
            return os.path.abspath(m.group(1))
    except OSError:
        pass
    return ""

def _build_vault_hash_map() -> dict:
    vmap = {}
    if not os.path.isdir(VAULT_DIR):
        return vmap
    for root, _, _ in os.walk(VAULT_DIR):
        rel = os.path.relpath(root, VAULT_DIR)
        if rel == ".":
            continue
        orig_dir = os.path.abspath("/" + rel)
        ph = get_dir_hash(orig_dir)
        lst = vmap.setdefault(ph, [])
        if orig_dir not in lst:
            lst.append(orig_dir)
    return vmap

def _resolve_orig_path_for_backup(
    orig_name: str, phash: str, diff_file: str, dmap: dict, vmap_cache: list
) -> tuple:
    """
    Löst den echten Originalpfad deterministisch auf:
      1) Aus .diff-Header (mit Hash- & Basename-Prüfung)
      2) Aus persistentem sentinel_dir_map.json
      3) Aus .shadow_vault Verzeichnis-Hashes
    Erfindet NIEMALS blind CENTRAL_BASE/<orig_name>.
    """
    # 1) Diff-Header
    diff_orig = extract_path_from_diff(diff_file)
    if diff_orig and os.path.basename(diff_orig) == orig_name:
        if not phash or get_path_hash(diff_orig) == phash:
            return diff_orig, True

    # 2) Persistente Dir-Map
    if phash:
        candidates = dmap.get(phash, [])
        if isinstance(candidates, str):
            candidates = [candidates]
        if len(candidates) == 1:
            return os.path.join(candidates[0], orig_name), True
        elif len(candidates) > 1:
            existing = [c for c in candidates if os.path.exists(os.path.join(c, orig_name))]
            if len(existing) == 1:
                return os.path.join(existing[0], orig_name), True

        # 3) Vault-Verzeichnis-Scan (lazy, einmalig pro Lauf)
        if not vmap_cache:
            vmap_cache.append(_build_vault_hash_map())
        vmap = vmap_cache[0]
        vcands = vmap.get(phash, [])
        if len(vcands) == 1:
            return os.path.join(vcands[0], orig_name), True
        elif len(vcands) > 1:
            existing_v = [
                c for c in vcands
                if os.path.exists(get_vault_path(os.path.join(c, orig_name)))
                or os.path.exists(os.path.join(c, orig_name))
            ]
            if len(existing_v) == 1:
                return os.path.join(existing_v[0], orig_name), True
    else:
        # Legacy-Backups ohne 6-Char-Hash: nur bei eindeutigem Treffer im Vault auflösen
        if not vmap_cache:
            vmap_cache.append(_build_vault_hash_map())
        vmap = vmap_cache[0]
        legacy_hits = []
        for dirs_list in vmap.values():
            for d in dirs_list:
                cand = os.path.join(d, orig_name)
                if os.path.exists(get_vault_path(cand)) or os.path.exists(cand):
                    if cand not in legacy_hits:
                        legacy_hits.append(cand)
        if len(legacy_hits) == 1:
            return legacy_hits[0], True

    # Nicht auflösbar -> explizit markieren statt falsches Zielverzeichnis erfinden
    tag = phash if phash else "legacy"
    return f"<UNRESOLVED:{tag}>/{orig_name}", False

def _parse_bak_filename(fname: str):
    """Gibt (orig_name, phash, tier_label, ts_str, ext) zurück oder None."""
    m1 = PATTERN_BAK_HASH.match(fname)
    if m1:
        return m1.group(1), m1.group(2), m1.group(3), m1.group(4), m1.group(5)
    m2 = PATTERN_BAK_TIER.match(fname)
    if m2:
        return m2.group(1), "", m2.group(2), m2.group(3), m2.group(4)
    m3 = PATTERN_BAK_LEG.match(fname)
    if m3:
        return m3.group(1), "", "T1", m3.group(2), m3.group(3)
    return None

def _is_entry_hash_valid(item: dict) -> bool:
    bak_file = item.get("bak_file", "")
    orig_path = item.get("orig_path", "")
    if not orig_path or orig_path.startswith("<UNRESOLVED:") or item.get("path_unresolved"):
        return False
    parsed = _parse_bak_filename(bak_file)
    if not parsed:
        return True
    orig_name, phash, _, _, _ = parsed
    if os.path.basename(orig_path) != orig_name:
        return False
    if phash and get_path_hash(orig_path) != phash:
        return False
    return True

def _save_index_unlocked(index_list: list):
    try:
        atomic_write_json(INDEX_FILE, index_list)
    except Exception as e:
        print(f"[SENTINEL-INDEX-ERR] {e}")

def _load_index_unlocked(force_repair: bool = False) -> tuple:
    """
    Lädt, bereinigt, dedupliziert und repariert den Index unter gehaltenem Lock.
    Rückgabe: (entries, stats_dict)
    """
    stats = {
        "removed_missing": 0,
        "removed_duplicates": 0,
        "repaired_paths": 0,
        "unresolved_paths": 0,
        "added_unindexed": 0,
    }
    entries = []
    modified = False

    if os.path.exists(INDEX_FILE):
        try:
            with open(INDEX_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, list):
                    entries = raw
                else:
                    raise ValueError("Index root is not a list")
        except Exception as e:
            # Korrupten Index zuerst sichern, bevor wir ihn neu aufbauen
            corrupt_copy = f"{INDEX_FILE}.corrupt.{int(time.time())}"
            try:
                shutil.copy2(INDEX_FILE, corrupt_copy)
            except OSError:
                pass
            print(f"[SENTINEL-INDEX-WARN] Korrupter Index gesichert ({corrupt_copy}): {e}")
            entries = []
            modified = True

    meta = _load_meta_unlocked()
    dmap = _load_dir_map_unlocked()
    dmap_dirty = False
    vmap_cache = []

    # 1) Vorhandene Einträge bereinigen (existierende bak_file) & nach bak_file deduplizieren
    by_bak = {}
    ordered_baks = []
    for item in entries:
        if not isinstance(item, dict):
            modified = True
            continue
        bf = item.get("bak_file", "")
        if not bf:
            modified = True
            continue
        bp = resolve_bak_path(bf)
        if not os.path.exists(bp):
            stats["removed_missing"] += 1
            modified = True
            continue

        # Größe gegen echte Backup-Datei abgleichen (falls früher 0 oder falsche cur_size)
        try:
            real_sz = os.path.getsize(bp)
            if item.get("size_bytes") != real_sz:
                item["size_bytes"] = real_sz
                modified = True
        except OSError:
            pass

        # Diff-Datei prüfen
        df = item.get("diff_file", "")
        if df and not os.path.exists(os.path.join(BACKUP_DIR, df)):
            item["diff_file"] = ""
            modified = True

        if bf in by_bak:
            # Duplikat gefunden: Eintrag mit gültigem Hash bevorzugen, sonst älteste ID behalten
            prev = by_bak[bf]
            if not _is_entry_hash_valid(prev) and _is_entry_hash_valid(item):
                item["id"] = prev.get("id", item.get("id"))
                by_bak[bf] = item
            stats["removed_duplicates"] += 1
            modified = True
            continue

        by_bak[bf] = item
        ordered_baks.append(bf)

    deduped = [by_bak[bf] for bf in ordered_baks]

    # Dir-Map aus allen bereits validen Einträgen anreichern
    for item in deduped:
        if _is_entry_hash_valid(item):
            if _register_dir_in_map_unlocked(os.path.dirname(item["orig_path"]), dmap):
                dmap_dirty = True

    # 2) Fehlerhafte/unaufgelöste orig_paths reparieren (Hash-Mismatch sofort heilen!)
    for item in deduped:
        bf = item.get("bak_file", "")
        parsed = _parse_bak_filename(bf)
        if not parsed:
            continue
        orig_name, phash, tier_label, _, _ = parsed

        # Bei fehlendem Hash-Mismatch aber bereits explizit unresolved: nochmal versuchen aufzulösen
        needs_fix = (not _is_entry_hash_valid(item)) or (force_repair and item.get("path_unresolved"))
        if needs_fix:
            df = item.get("diff_file", "")
            if not df and bf.endswith(".bak"):
                cand_df = bf[:-4] + ".diff"
                if os.path.exists(os.path.join(BACKUP_DIR, cand_df)):
                    df = cand_df
                    item["diff_file"] = df
                    modified = True

            resolved, ok = _resolve_orig_path_for_backup(orig_name, phash, df, dmap, vmap_cache)
            if ok:
                if item.get("orig_path") != resolved or item.get("path_unresolved"):
                    item["orig_path"] = resolved
                    item.pop("path_unresolved", None)
                    stats["repaired_paths"] += 1
                    modified = True
                    if _register_dir_in_map_unlocked(os.path.dirname(resolved), dmap):
                        dmap_dirty = True
            else:
                if item.get("orig_path") != resolved or not item.get("path_unresolved"):
                    item["orig_path"] = resolved
                    item["path_unresolved"] = True
                    modified = True
                stats["unresolved_paths"] += 1
        else:
            if item.get("path_unresolved"):
                item.pop("path_unresolved", None)
                modified = True

    entries = deduped
    existing_baks = set(by_bak.keys())

    # Höchste jemals vergebene ID aus Meta + aktuellem Index sichern
    max_existing_id = max([int(item.get("id", 0)) for item in entries], default=0)
    last_id = max(int(meta.get("last_id", 0)), max_existing_id)

    # ID-Kollisionen im Bestand ausschließen
    seen_ids = set()
    for item in entries:
        cur_id = int(item.get("id", 0))
        if cur_id <= 0 or cur_id in seen_ids:
            last_id += 1
            item["id"] = last_id
            modified = True
        seen_ids.add(item["id"])

    # 3) Nicht-indexierte Backup-Dateien im BACKUP_DIR sauber aufnehmen
    if os.path.exists(BACKUP_DIR):
        for fname in sorted(os.listdir(BACKUP_DIR)):
            if fname in existing_baks or fname in PROTECTED_BACKUP_FILES or fname.startswith(".tmp_sentinel_"):
                continue
            parsed = _parse_bak_filename(fname)
            if not parsed:
                continue

            orig_name, phash, tier_label, ts_str, _ = parsed
            fpath = os.path.join(BACKUP_DIR, fname)
            if not os.path.isfile(fpath):
                continue

            diff_file = fname[:-4] + ".diff" if fname.endswith(".bak") else ""
            if diff_file and not os.path.exists(os.path.join(BACKUP_DIR, diff_file)):
                diff_file = ""

            resolved_path, ok = _resolve_orig_path_for_backup(orig_name, phash, diff_file, dmap, vmap_cache)
            if ok:
                if _register_dir_in_map_unlocked(os.path.dirname(resolved_path), dmap):
                    dmap_dirty = True
            else:
                stats["unresolved_paths"] += 1

            try:
                file_size = os.path.getsize(fpath)
                file_mtime = os.path.getmtime(fpath)
            except OSError:
                continue

            try:
                formatted_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.strptime(ts_str, "%Y%m%d_%H%M%S"))
            except Exception:
                formatted_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(file_mtime))

            last_id += 1
            new_entry = {
                "id": last_id,
                "orig_path": resolved_path,
                "bak_file": fname,
                "diff_file": diff_file,
                "tier": tier_label,
                "timestamp": formatted_ts,
                "size_bytes": file_size,
            }
            if not ok:
                new_entry["path_unresolved"] = True

            entries.append(new_entry)
            existing_baks.add(fname)
            stats["added_unindexed"] += 1
            modified = True

    if last_id != meta.get("last_id", 0):
        meta["last_id"] = last_id
        _save_meta_unlocked(meta)

    if dmap_dirty:
        _save_dir_map_unlocked(dmap)

    if modified:
        _save_index_unlocked(entries)

    return entries, stats

def load_index() -> list:
    with index_lock():
        entries, _ = _load_index_unlocked()
        return entries

def repair_index() -> dict:
    """Führt eine vollständige Index-Prüfung, Deduplizierung und Pfad-Reparatur durch."""
    with index_lock():
        entries, stats = _load_index_unlocked(force_repair=True)
        stats["total_entries"] = len(entries)
        return stats

def save_index(index_list: list):
    with index_lock():
        _save_index_unlocked(index_list)

def _prune_tier_group_in_index_unlocked(idx: list, bak_name: str, protect_bak: str = "") -> list:
    """Begrenzt genau die betroffene (orig_name, phash, tier)-Gruppe sofort auf MAX_COPIES_PER_TIER."""
    parsed = _parse_bak_filename(bak_name)
    if not parsed:
        return idx
    target_key = (parsed[0], parsed[1] or "legacy", parsed[2])

    group_entries = []
    for item in idx:
        bf = item.get("bak_file", "")
        p = _parse_bak_filename(bf)
        if not p:
            continue
        if (p[0], p[1] or "legacy", p[2]) == target_key:
            snap_ts = _extract_snapshot_epoch(p[3], resolve_bak_path(bf))
            group_entries.append((snap_ts, int(item.get("id", 0)), bf, item))

    if len(group_entries) <= MAX_COPIES_PER_TIER:
        return idx

    group_entries.sort(key=lambda x: (x[0], x[1]), reverse=True)
    to_remove_baks = set()
    kept = 0
    for _, _, bf, item in group_entries:
        if bf == protect_bak:
            kept += 1
            continue
        if kept < MAX_COPIES_PER_TIER:
            kept += 1
            continue
        to_remove_baks.add(bf)
        bp = resolve_bak_path(bf)
        try:
            if os.path.exists(bp):
                os.remove(bp)
        except OSError:
            pass
        df = item.get("diff_file") or (bf[:-4] + ".diff" if bf.endswith(".bak") else "")
        if df:
            dp = os.path.join(BACKUP_DIR, df)
            try:
                if os.path.exists(dp):
                    os.remove(dp)
            except OSError:
                pass

    if not to_remove_baks:
        return idx
    return [item for item in idx if item.get("bak_file") not in to_remove_baks]

def record_backup(
    orig_path: str,
    bak_name: str,
    diff_name: str,
    size_bytes: int,
    tier_label: str,
    prune_tier: bool = True,
    protect_bak: str = "",
):
    abs_orig = os.path.abspath(orig_path)
    with index_lock():
        idx, _ = _load_index_unlocked()
        dmap = _load_dir_map_unlocked()
        if _register_dir_in_map_unlocked(os.path.dirname(abs_orig), dmap):
            _save_dir_map_unlocked(dmap)

        # Niemals eine zweite ID für dieselbe bak_file vergeben
        for existing in idx:
            if existing.get("bak_file") == bak_name:
                existing["orig_path"] = abs_orig
                existing["diff_file"] = diff_name
                existing["tier"] = tier_label
                existing["size_bytes"] = size_bytes
                existing["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")
                existing.pop("path_unresolved", None)
                if prune_tier:
                    idx = _prune_tier_group_in_index_unlocked(idx, bak_name, protect_bak=protect_bak)
                _save_index_unlocked(idx)
                return existing["id"]

        meta = _load_meta_unlocked()
        max_existing = max([int(item.get("id", 0)) for item in idx], default=0)
        next_id = max(int(meta.get("last_id", 0)), max_existing) + 1

        entry = {
            "id": next_id,
            "orig_path": abs_orig,
            "bak_file": bak_name,
            "diff_file": diff_name,
            "tier": tier_label,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "size_bytes": size_bytes,
        }
        idx.append(entry)
        if prune_tier:
            idx = _prune_tier_group_in_index_unlocked(idx, bak_name, protect_bak=protect_bak)
        meta["last_id"] = next_id
        _save_meta_unlocked(meta)
        _save_index_unlocked(idx)
        return next_id

def discover_markers() -> dict:
    targets = {}
    lines = _find_marker_files()

    for mpath in lines:
        if not os.path.isfile(mpath):
            continue
        watch_root = os.path.abspath(os.path.dirname(mpath))
        if is_sentinel_internal(watch_root):
            continue

        size_mb, start_tier, end_tier = parse_marker_file(mpath)
        targets[watch_root] = (size_mb * 1024 * 1024, start_tier, end_tier)

    return targets

def find_nearest_marker(start_dir: str):
    cur = os.path.abspath(start_dir)
    while True:
        m1 = os.path.join(cur, "sentinel_marker")
        m2 = os.path.join(cur, ".sentinel_marker")
        if os.path.isfile(m1):
            return cur, m1
        if os.path.isfile(m2):
            return cur, m2
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None, None

def get_sha256(filepath: str) -> str:
    try:
        h = hashlib.sha256()
        with open(filepath, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""

def is_monitored_file(path: str) -> bool:
    base = os.path.basename(path)
    if base in ("sentinel_marker", ".sentinel_marker") or base.startswith(".tmp_sentinel_"):
        return False
    if is_sentinel_internal(path):
        return False
    return True

def get_vault_path(abs_path: str) -> str:
    clean_path = os.path.abspath(abs_path).lstrip("/")
    return os.path.join(VAULT_DIR, clean_path)

def is_under_any_marker(abs_path: str) -> bool:
    """True nur, wenn abs_path unter mindestens einem aktiven Root in marker_targets liegt."""
    if not marker_targets:
        return False
    abs_p = os.path.abspath(abs_path)
    return any(is_under_root(abs_p, root) for root in marker_targets.keys())

def get_params_for_file(abs_path: str) -> tuple:
    matched_root = None
    matched_params = (DEFAULT_MAX_FILE_MB * 1024 * 1024, DEFAULT_START_TIER, DEFAULT_END_TIER)
    abs_p = os.path.abspath(abs_path)
    for root, params in marker_targets.items():
        if is_under_root(abs_p, root):
            if matched_root is None or len(root) > len(matched_root):
                matched_root = root
                matched_params = params
    return matched_params

def hydrate_tier_last_snapshot():
    """Lädt die letzten Snapshot-Zeitstempel je (orig_path, tier_k) aus dem Index."""
    idx = load_index()
    loaded = 0
    for item in idx:
        orig_path = item.get("orig_path", "")
        if not orig_path or orig_path.startswith("<UNRESOLVED:") or item.get("path_unresolved"):
            continue
        tier_str = str(item.get("tier", "T1"))
        try:
            tier_k = int(tier_str.replace("T", ""))
        except ValueError:
            continue
        ts_val = 0.0
        ts_str = item.get("timestamp", "")
        if ts_str:
            try:
                ts_val = time.mktime(time.strptime(ts_str, "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                ts_val = 0.0
        if ts_val <= 0:
            bp = resolve_bak_path(item.get("bak_file", ""))
            if os.path.exists(bp):
                try:
                    ts_val = os.path.getmtime(bp)
                except OSError:
                    ts_val = 0.0
        if ts_val > 0:
            key = (os.path.abspath(orig_path), tier_k)
            if ts_val > tier_last_snapshot.get(key, 0.0):
                tier_last_snapshot[key] = ts_val
                loaded += 1
    print(f"[DAEMON] Hydrated {loaded} tier snapshot timestamps across T1..T{MAX_ALLOWED_TIERS}.")

def _extract_snapshot_epoch(ts_str: str, fpath: str) -> float:
    try:
        return time.mktime(time.strptime(ts_str, "%Y%m%d_%H%M%S"))
    except Exception:
        try:
            return os.path.getmtime(fpath)
        except OSError:
            return 0.0

def _is_backup_dir_over_cap() -> bool:
    """Prüft leichtgewichtig, ob reguläre Dateien in BACKUP_DIR das 500-MB-Ceiling überschreiten."""
    if not os.path.isdir(BACKUP_DIR):
        return False
    max_bytes = MAX_BACKUP_DIR_MB * 1024 * 1024
    total_size = 0
    try:
        for fname in os.listdir(BACKUP_DIR):
            fpath = os.path.join(BACKUP_DIR, fname)
            try:
                if os.path.isfile(fpath):
                    total_size += os.path.getsize(fpath)
                    if total_size > max_bytes:
                        return True
            except OSError:
                continue
    except OSError:
        return False
    return False

def auto_prune_backups():
    global last_prune_ts
    now = time.time()
    last_prune_ts = now

    if not os.path.isdir(BACKUP_DIR):
        return

    with index_lock():
        deleted_count = 0
        freed_bytes = 0
        file_groups = {}
        all_diff_files = []

        for fname in os.listdir(BACKUP_DIR):
            if fname in PROTECTED_BACKUP_FILES or fname.startswith(".tmp_sentinel_") or ".corrupt." in fname:
                continue
            fpath = os.path.join(BACKUP_DIR, fname)
            if not os.path.isfile(fpath):
                continue

            if fname.startswith("diff-") and fname.endswith(".log"):
                try:
                    st = os.stat(fpath)
                    if (now - st.st_mtime) > (MAX_LOG_AGE_DAYS * 86400):
                        freed_bytes += st.st_size
                        os.remove(fpath)
                        deleted_count += 1
                except OSError:
                    pass
                continue

            if fname.endswith(".diff"):
                all_diff_files.append((fname, fpath))
                continue

            parsed = _parse_bak_filename(fname)
            if not parsed:
                continue

            orig_name, phash, tier_tag, ts_str, _ = parsed
            key = (orig_name, phash or "legacy", tier_tag)
            snap_ts = _extract_snapshot_epoch(ts_str, fpath)
            try:
                fsize = os.path.getsize(fpath)
            except OSError:
                continue

            file_groups.setdefault(key, []).append((fname, fpath, snap_ts, fsize))

        # 1) Pro Datei, Pfad-Hash und Tier rotieren (max MAX_COPIES_PER_TIER + Retention)
        for key, items in file_groups.items():
            _, _, tier_tag = key
            try:
                tier_num = int(tier_tag.replace("T", ""))
            except ValueError:
                tier_num = 1

            tier_retention_sec = get_tier_retention_days(tier_num) * 86400
            items.sort(key=lambda x: x[2], reverse=True)

            for idx, (fname, fpath, snap_ts, size) in enumerate(items):
                should_prune = False
                if idx >= MAX_COPIES_PER_TIER:
                    should_prune = True
                elif (now - snap_ts) > tier_retention_sec:
                    should_prune = True

                if should_prune:
                    try:
                        os.remove(fpath)
                        deleted_count += 1
                        freed_bytes += size
                        diff_twin = fpath[:-4] + ".diff" if fpath.endswith(".bak") else ""
                        if diff_twin and os.path.exists(diff_twin):
                            try:
                                freed_bytes += os.path.getsize(diff_twin)
                                os.remove(diff_twin)
                                deleted_count += 1
                            except OSError:
                                pass
                    except OSError:
                        pass

        # 2) Verwaiste .diff-Dateien ohne zugehörige .bak entfernen
        for fname, fpath in all_diff_files:
            if not os.path.exists(fpath):
                continue
            bak_twin = fpath[:-5] + ".bak"
            if not os.path.exists(bak_twin):
                try:
                    freed_bytes += os.path.getsize(fpath)
                    os.remove(fpath)
                    deleted_count += 1
                except OSError:
                    pass

        # 3) Global-Cap-Schutz (tier-bewusst: erst niedrige Tiers T1 -> T2 -> ..., niemals geschützte Dateien!)
        total_size = 0
        prunable_backups = []
        for fname in os.listdir(BACKUP_DIR):
            fpath = os.path.join(BACKUP_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                fsize = os.path.getsize(fpath)
            except OSError:
                continue
            total_size += fsize

            if fname in PROTECTED_BACKUP_FILES or fname.startswith(".tmp_sentinel_") or ".corrupt." in fname:
                continue
            parsed = _parse_bak_filename(fname)
            if not parsed:
                continue
            _, _, tier_tag, ts_str, _ = parsed
            try:
                tier_num = int(tier_tag.replace("T", ""))
            except ValueError:
                tier_num = 1
            snap_ts = _extract_snapshot_epoch(ts_str, fpath)
            prunable_backups.append((tier_num, snap_ts, fpath, fsize))

        max_bytes = MAX_BACKUP_DIR_MB * 1024 * 1024
        if total_size > max_bytes:
            # Niedrigste Tiers & älteste Snapshots zuerst bereinigen, Langzeit-Anker T5/T6 schützen
            prunable_backups.sort(key=lambda x: (x[0], x[1]))
            for _, _, fpath, size in prunable_backups:
                if total_size <= max_bytes * 0.8:
                    break
                try:
                    os.remove(fpath)
                    total_size -= size
                    freed_bytes += size
                    deleted_count += 1
                    diff_twin = fpath[:-4] + ".diff" if fpath.endswith(".bak") else ""
                    if diff_twin and os.path.exists(diff_twin):
                        try:
                            dsz = os.path.getsize(diff_twin)
                            os.remove(diff_twin)
                            total_size -= dsz
                            freed_bytes += dsz
                            deleted_count += 1
                        except OSError:
                            pass
                except OSError:
                    pass

        if deleted_count > 0:
            freed_mb = round(freed_bytes / (1024 * 1024), 2)
            print(f"[PRUNE] Cascade pruning complete: {deleted_count} versions cleaned ({freed_mb} MB freed).")
            # Index direkt unter gehaltenem Lock mit den entfernten Dateien abgleichen
            _load_index_unlocked()

def sync_dir_to_vault(target_dir: str) -> tuple:
    count = 0
    ejected_count = 0
    if not os.path.isdir(target_dir) or is_sentinel_internal(target_dir):
        return count, ejected_count

    discovered_dirs = set()
    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if not is_sentinel_internal(os.path.join(root, d)) and not os.path.islink(os.path.join(root, d))]
        discovered_dirs.add(os.path.abspath(root))
        for f in files:
            full_path = os.path.join(root, f)
            if not is_monitored_file(full_path) or not is_regular_file(full_path):
                continue

            max_bytes, _, _ = get_params_for_file(full_path)
            try:
                cur_size = os.path.getsize(full_path)
            except OSError:
                continue

            vault_path = get_vault_path(full_path)

            if cur_size > max_bytes:
                if os.path.exists(vault_path):
                    try:
                        os.remove(vault_path)
                        ejected_count += 1
                    except OSError:
                        pass
                continue

            try:
                if not os.path.exists(vault_path) or get_sha256(full_path) != get_sha256(vault_path):
                    atomic_copy_file(full_path, vault_path, touch_mtime=False)
                    count += 1
            except OSError as e:
                print(f"[VAULT-WARN] Skipping {full_path}: {e}")

    if discovered_dirs:
        with index_lock():
            dmap = _load_dir_map_unlocked()
            dirty = False
            for d in discovered_dirs:
                if _register_dir_in_map_unlocked(d, dmap):
                    dirty = True
            if dirty:
                _save_dir_map_unlocked(dmap)

    return count, ejected_count

def sync_initial_vault():
    total_count = 0
    total_ejected = 0

    top_roots = []
    for root_dir in sorted(marker_targets.keys(), key=len):
        if not any(is_under_root(root_dir, parent) for parent in top_roots):
            top_roots.append(root_dir)

    for root_dir in top_roots:
        c, e = sync_dir_to_vault(root_dir)
        total_count += c
        total_ejected += e

    print(f"[VAULT] Sync complete: {total_count} active files tracked ({total_ejected} oversized files ejected).")
    auto_prune_backups()

def handle_file_written(abs_path: str):
    if not is_monitored_file(abs_path) or not is_regular_file(abs_path):
        return
    if not is_under_any_marker(abs_path):
        return

    vault_path = get_vault_path(abs_path)
    max_bytes, start_tier, end_tier = get_params_for_file(abs_path)

    try:
        cur_size = os.path.getsize(abs_path)
    except OSError:
        return

    if cur_size > max_bytes:
        if os.path.exists(vault_path):
            try:
                os.remove(vault_path)
                size_mb = round(cur_size / (1024 * 1024), 2)
                limit_mb = round(max_bytes / (1024 * 1024), 1)
                print(f"[VAULT-EJECT] Ceiling exceeded ({size_mb} MB > {limit_mb} MB): {abs_path}")
            except OSError:
                pass
        return

    new_hash = get_sha256(abs_path)
    if not new_hash:
        return

    ts = time.strftime("%Y%m%d_%H%M%S")
    base_name = os.path.basename(abs_path)
    phash = get_path_hash(abs_path)
    now = time.time()

    if os.path.exists(vault_path) and is_regular_file(vault_path):
        old_hash = get_sha256(vault_path)
        if old_hash and old_hash != new_hash:
            due_tiers = [
                k for k in range(start_tier, end_tier + 1)
                if (now - tier_last_snapshot.get((abs_path, k), 0.0)) >= get_tier_interval(k)
            ]

            # Diff nur einmalig berechnen und Binärdateien überspringen
            diff_lines = None
            if due_tiers and not is_binary_file(vault_path) and not is_binary_file(abs_path):
                try:
                    with open(vault_path, "r", encoding="utf-8", errors="replace") as fo, \
                         open(abs_path, "r", encoding="utf-8", errors="replace") as fn:
                        old_lines = fo.readlines()
                        new_lines = fn.readlines()
                    diff_lines = list(difflib.unified_diff(
                        old_lines, new_lines,
                        fromfile=f"BACKUP: {abs_path}",
                        tofile=f"CURRENT: {abs_path}",
                        lineterm="\n"
                    ))
                except OSError:
                    diff_lines = None

            for k in due_tiers:
                tier_interval = get_tier_interval(k)
                bak_name = f"{base_name}.{phash}.T{k}.{ts}.bak"
                bak_path = os.path.join(BACKUP_DIR, bak_name)
                try:
                    atomic_copy_file(vault_path, bak_path, touch_mtime=True)
                    bak_size = os.path.getsize(bak_path)
                except OSError as e:
                    print(f"[BACKUP-ERR-T{k}] {abs_path}: {e}")
                    continue

                diff_name = ""
                if diff_lines:
                    cand_diff = f"{base_name}.{phash}.T{k}.{ts}.diff"
                    diff_path = os.path.join(BACKUP_DIR, cand_diff)
                    try:
                        with open(diff_path, "w", encoding="utf-8") as df:
                            df.write(f"=== AUTO-DIFF (T{k}): {abs_path} ===\n")
                            df.write(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')} | Interval: {tier_interval}s\n\n")
                            df.writelines(diff_lines)
                        diff_name = cand_diff
                    except OSError:
                        diff_name = ""

                record_backup(abs_path, bak_name, diff_name, bak_size, f"T{k}")
                tier_last_snapshot[(abs_path, k)] = now
                print(f"[BACKUP-T{k}] {abs_path} -> {bak_name}")

            try:
                atomic_copy_file(abs_path, vault_path, touch_mtime=False)
            except OSError as e:
                print(f"[VAULT-UPDATE-ERR] {abs_path}: {e}")
    else:
        try:
            atomic_copy_file(abs_path, vault_path, touch_mtime=False)
            register_dir_hash(abs_path)
            print(f"[VAULT-NEW] {abs_path}")
        except OSError as e:
            print(f"[VAULT-NEW-ERR] {abs_path}: {e}")

def handle_file_deleted(abs_path: str):
    if not is_monitored_file(abs_path):
        return
    if not is_under_any_marker(abs_path):
        return

    vault_path = get_vault_path(abs_path)
    base_name = os.path.basename(abs_path)
    phash = get_path_hash(abs_path)
    _, start_tier, _ = get_params_for_file(abs_path)

    if os.path.exists(vault_path) and is_regular_file(vault_path):
        ts = time.strftime("%Y%m%d_%H%M%S")
        del_bak = f"{base_name}.{phash}.T{start_tier}.{ts}.deleted.bak"
        bak_path = os.path.join(BACKUP_DIR, del_bak)
        try:
            atomic_copy_file(vault_path, bak_path, touch_mtime=True)
            bak_size = os.path.getsize(bak_path)
            record_backup(abs_path, del_bak, "", bak_size, f"T{start_tier}")
            os.remove(vault_path)
            print(f"[DELETION] {abs_path} -> {del_bak}")
        except OSError as e:
            print(f"[DELETION-ERR] {abs_path}: {e}")

def open_in_nano(target_path: str):
    if not os.path.exists(target_path):
        print(f"[ERROR] File does not exist: {target_path}")
        return
    try:
        subprocess.run(["nano", "-v", target_path])
    except Exception:
        try:
            subprocess.run(["nano", target_path])
        except Exception as e:
            print(f"[ERROR] Could not launch nano: {e}")

def run_daemon():
    global running, last_signal, last_prune_ts, pending_writes, marker_targets
    _install_safe_excepthook()
    running = True
    last_signal = None
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    marker_targets = discover_markers()

    print(f"[DAEMON] Guard active v{__version__}. Storage: {CENTRAL_BASE}")
    for root, (max_bytes, start_tier, end_tier) in marker_targets.items():
        print(f"  * {root} [Limit: {max_bytes // (1024*1024)} MB | Active Tiers: T{start_tier}..T{end_tier}]")

    sync_initial_vault()
    hydrate_tier_last_snapshot()

    inotify_fd = libc.inotify_init1(0)
    if inotify_fd < 0:
        print("[ERROR] inotify_init1 failed!")
        sys.exit(1)

    wd_to_dir = {}
    moved_dir_cookies = {}
    warned_enospc = False

    def add_watch_recursive(path: str):
        nonlocal warned_enospc
        if not os.path.isdir(path) or os.path.islink(path) or is_sentinel_internal(path):
            return
        for root, dirs, _ in os.walk(path):
            dirs[:] = [
                d for d in dirs
                if not is_sentinel_internal(os.path.join(root, d))
                and not os.path.islink(os.path.join(root, d))
            ]
            wd = libc.inotify_add_watch(inotify_fd, root.encode("utf-8"), EVENT_MASK)
            if wd >= 0:
                wd_to_dir[wd] = root
            else:
                err = ctypes.get_errno()
                if err == 28 and not warned_enospc:
                    warned_enospc = True
                    print("[DAEMON-WARN] inotify watch limit reached (increase fs.inotify.max_user_watches)!")

    for p in marker_targets.keys():
        add_watch_recursive(p)

    print(f"[DAEMON] Watching {len(wd_to_dir)} directories recursively.")

    poll = select.poll()
    poll.register(inotify_fd, select.POLLIN)
    last_cap_check_ts = time.time()

    while running:
        try:
            now = time.time()
            if now - last_prune_ts > PRUNE_INTERVAL_SEC:
                auto_prune_backups()
                last_cap_check_ts = now
            elif now - last_cap_check_ts >= CAP_CHECK_INTERVAL_SEC:
                last_cap_check_ts = now
                if _is_backup_dir_over_cap():
                    auto_prune_backups()

            if moved_dir_cookies:
                stale_cookies = [c for c, (_, ts_c) in moved_dir_cookies.items() if now - ts_c > 5.0]
                for c in stale_cookies:
                    del moved_dir_cookies[c]

            if pending_writes:
                ready_to_write = []
                for fpath, (first_ts, last_ts) in list(pending_writes.items()):
                    if (now - last_ts >= COOLDOWN_SEC) or (now - first_ts >= 30.0):
                        ready_to_write.append(fpath)

                for fpath in ready_to_write:
                    del pending_writes[fpath]
                    handle_file_written(fpath)

            events = poll.poll(500)
            if not events:
                continue

            raw = os.read(inotify_fd, 65536)
            offset = 0
            while offset < len(raw):
                wd, mask, cookie, length = struct.unpack_from("iIII", raw, offset)
                offset += 16
                name = raw[offset:offset + length].rstrip(b"\x00").decode("utf-8", errors="replace")
                offset += length

                if mask & IN_IGNORED:
                    wd_to_dir.pop(wd, None)
                    continue

                dir_path = wd_to_dir.get(wd)
                if not dir_path or not name:
                    continue

                full_path = os.path.join(dir_path, name)

                if mask & IN_ISDIR:
                    if mask & IN_MOVED_FROM and cookie:
                        moved_dir_cookies[cookie] = (full_path, time.time())
                    elif (mask & (IN_CREATE | IN_MOVED_TO)) and not is_sentinel_internal(full_path):
                        if (mask & IN_MOVED_TO) and cookie and cookie in moved_dir_cookies:
                            old_prefix, _ = moved_dir_cookies.pop(cookie)
                            for w_id, w_path in list(wd_to_dir.items()):
                                if w_path == old_prefix:
                                    wd_to_dir[w_id] = full_path
                                elif w_path.startswith(old_prefix + os.sep):
                                    wd_to_dir[w_id] = full_path + w_path[len(old_prefix):]
                        add_watch_recursive(full_path)
                        sync_dir_to_vault(full_path)
                    continue

                if name in ("sentinel_marker", ".sentinel_marker"):
                    if mask & (IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_MOVED_FROM):
                        old_roots = set(marker_targets.keys())
                        marker_targets = discover_markers()
                        new_roots = set(marker_targets.keys())
                        for w_id, w_path in list(wd_to_dir.items()):
                            if not any(is_under_root(w_path, r) for r in new_roots):
                                libc.inotify_rm_watch(inotify_fd, w_id)
                                wd_to_dir.pop(w_id, None)
                        for nr in sorted(new_roots - old_roots, key=len):
                            add_watch_recursive(nr)
                            sync_dir_to_vault(nr)
                        print(f"[DAEMON] Marker policy reloaded ({len(marker_targets)} active roots, {len(wd_to_dir)} watched dirs).")
                    continue

                if mask & (IN_CLOSE_WRITE | IN_MOVED_TO):
                    if COOLDOWN_SEC <= 0:
                        handle_file_written(full_path)
                    else:
                        event_time = time.time()
                        if full_path in pending_writes:
                            pending_writes[full_path] = (pending_writes[full_path][0], event_time)
                        else:
                            pending_writes[full_path] = (event_time, event_time)

                elif mask & (IN_DELETE | IN_MOVED_FROM):
                    if full_path in pending_writes:
                        del pending_writes[full_path]
                    handle_file_deleted(full_path)

        except Exception as e:
            if running:
                print(f"[ERROR] {e}")
                time.sleep(1)

    if last_signal is not None:
        print(f"[SENTINEL] Signal {last_signal} received. Terminating guard service...")

    if pending_writes:
        for fpath in list(pending_writes.keys()):
            handle_file_written(fpath)
        pending_writes.clear()

    os.close(inotify_fd)
    print("[DAEMON] Stopped.")

def _reap_orphan_daemons():
    """Stoppt Legacy-Services und terminiert verwaiste Sentinel-Daemons ohne die eigene PID zu treffen."""
    my_pid = os.getpid()
    parent_pid = os.getppid()
    try:
        subprocess.run(["systemctl", "stop", "shadow-sentinel"], stderr=subprocess.DEVNULL)
        for legacy_svc in ("mre-sentinel", "mre_filesystem_sentinel"):
            subprocess.run(["systemctl", "stop", legacy_svc], stderr=subprocess.DEVNULL)
            subprocess.run(["systemctl", "disable", legacy_svc], stderr=subprocess.DEVNULL)
    except Exception:
        pass

    orphan_pids = []
    if os.path.isdir("/proc"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid in (my_pid, parent_pid, 1):
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    raw_cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
            except OSError:
                continue
            if not raw_cmd:
                continue
            is_legacy = ("mre_filesystem_sentinel.py" in raw_cmd) or ("test_user_env" in raw_cmd and "sentinel" in raw_cmd)
            is_orphan_daemon = ("shadow_sentinel.core" in raw_cmd and ("daemon" in raw_cmd or " run" in raw_cmd))
            if is_legacy or is_orphan_daemon:
                orphan_pids.append(pid)

    for pid in orphan_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if orphan_pids:
        time.sleep(0.5)
        for pid in orphan_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

def manage_service(action: str):
    valid_actions = ("install", "restart", "status", "stop", "start")
    if action not in valid_actions:
        print(f"[ERROR] Unknown service action '{action}'. Use: {' | '.join(valid_actions)}")
        sys.exit(1)

    if action == "status":
        subprocess.run(["systemctl", "status", "shadow-sentinel"])
        return

    if os.geteuid() != 0:
        print(f"{CLR_YELLOW}[ERROR] Root privileges required for 'sentinel service {action}'. Run with sudo.{CLR_RESET}")
        sys.exit(1)

    service_file = "/etc/systemd/system/shadow-sentinel.service"
    py_exec = sys.executable or shutil.which("python3")

    if action in ("install", "restart"):
        _reap_orphan_daemons()
        content = f"""[Unit]
Description=Shadow Sentinel - Autonomous Filesystem Revision & Backup Guard
After=network.target

[Service]
Type=simple
ExecStart={py_exec} -m shadow_sentinel.core daemon
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
        try:
            with open(service_file, "w", encoding="utf-8") as f:
                f.write(content)
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "enable", "shadow-sentinel"], check=True)
            subprocess.run(["systemctl", "restart", "shadow-sentinel"], check=True)
            verb = "Installed and started" if action == "install" else "Restarted"
            print(f"[SERVICE] {verb} cleanly ({py_exec}): {service_file}")
        except Exception as e:
            print(f"[ERROR] Service {action} failed: {e}")
            sys.exit(1)
    elif action == "start":
        _reap_orphan_daemons()
        subprocess.run(["systemctl", "start", "shadow-sentinel"])
    elif action == "stop":
        subprocess.run(["systemctl", "stop", "shadow-sentinel"])

def print_version():
    print(f"Shadow Sentinel v{__version__}")
    print(f"{__copyright__}")
    print(f"License: {__license__} (Creative Commons Attribution-ShareAlike 3.0 Germany)")
    print("Project: https://github.com/automatician/shadow-sentinel")

def fetch_release_notes(ver: str) -> dict:
    local_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "release_notes", f"v{ver}.json")
    if os.path.exists(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    url = f"https://raw.githubusercontent.com/automatician/shadow-sentinel/main/release_notes/v{ver}.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "shadow-sentinel-cli"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return {}

def show_whats_new(target_version=None):
    ver = target_version or __version__
    data = fetch_release_notes(ver)

    div = f"{CLR_ICE}{'─' * 83}{CLR_RESET}"
    print(f"\n{div}")
    print(f" {CLR_LUM_BLUE}Shadow Sentinel v{ver}{CLR_RESET}  {CLR_DIM}Release Notes & Patch Highlights{CLR_RESET}")
    print(f"{div}")

    if not data:
        print(f"  {CLR_YELLOW}No patch notes found for v{ver}. Visit: https://github.com/automatician/shadow-sentinel{CLR_RESET}")
    else:
        print(f"  {CLR_ICE}Title:{CLR_RESET}        {CLR_CYAN}{data.get('title', 'Maintenance Release')}{CLR_RESET}")
        print(f"  {CLR_ICE}Date:{CLR_RESET}         {CLR_DIM}{data.get('date', 'Recent')}{CLR_RESET}")
        print(f"\n  {CLR_ICE}What was fixed & improved:{CLR_RESET}")
        for item in data.get("highlights", []):
            print(f"    {CLR_GREEN}•{CLR_RESET} {item}")
        print(f"\n  {CLR_ICE}Upgrade:{CLR_RESET}      {CLR_CYAN}{data.get('upgrade_command', 'pip install --upgrade shadow-sentinel')}{CLR_RESET}")
    print(f"{div}\n")

def _parse_strict_semver(ver: str):
    if not ver:
        return None
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)\s*$", str(ver))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))

def check_for_updates():
    try:
        now = time.time()
        latest_v = None
        try:
            with index_lock():
                meta = _load_meta_unlocked()
                last_chk = float(meta.get("last_update_check", 0))
                if (now - last_chk) < 21600 and "latest_pypi_version" in meta:
                    latest_v = meta.get("latest_pypi_version")
        except Exception:
            meta = None

        if latest_v is None:
            url = "https://pypi.org/pypi/shadow-sentinel/json"
            req = urllib.request.Request(url, headers={"User-Agent": "shadow-sentinel-cli"})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                data = json.loads(resp.read().decode())
                latest_v = data.get("info", {}).get("version") or ""
            try:
                with index_lock():
                    meta = _load_meta_unlocked()
                    meta["last_update_check"] = now
                    meta["latest_pypi_version"] = latest_v
                    _save_meta_unlocked(meta)
            except Exception:
                pass

        cur_sv = _parse_strict_semver(__version__)
        lat_sv = _parse_strict_semver(latest_v)
        if cur_sv and lat_sv and lat_sv > cur_sv:
            notes = fetch_release_notes(latest_v)
            print(f"\n{CLR_YELLOW}───────────────────────────────────────────────────────────────────────────────────{CLR_RESET}")
            print(f"  {CLR_ICE}[UPDATE AVAILABLE]{CLR_RESET} New version on PyPI: {CLR_CYAN}v{__version__}{CLR_RESET} ➔ {CLR_GREEN}v{latest_v}{CLR_RESET}")
            if notes and "highlights" in notes:
                print(f"  {CLR_ICE}Patch highlights in v{latest_v}:{CLR_RESET}")
                for h in notes.get("highlights", [])[:3]:
                    print(f"    {CLR_GREEN}•{CLR_RESET} {h}")
            print(f"  {CLR_ICE}Upgrade command:{CLR_RESET}   {CLR_CYAN}pip install --upgrade shadow-sentinel && sentinel restart{CLR_RESET}")
            print(f"  {CLR_DIM}Run 'sentinel whatsnew' for full changelog details.{CLR_RESET}")
            print(f"{CLR_YELLOW}───────────────────────────────────────────────────────────────────────────────────{CLR_RESET}\n")
    except Exception:
        pass

def show_help():
    manual = f"""
====================================================================================================
SHADOW SENTINEL v{__version__} - MULTI-TENANT DECADE-TIER CASCADE REVISION GUARD
====================================================================================================

VERSION & LICENSE
  Version:     v{__version__}
  Author:      {__author__}
  Copyright:   {__copyright__}
  License:     {__license__} (Creative Commons Attribution-ShareAlike 3.0 DE)
  Repository:  https://github.com/automatician/shadow-sentinel

DECADE-TIER CASCADE ARCHITECTURE
  Sentinel organizes backups into geometric decade ring buffers (powers of 10):
    - T1 (3s):       Immediate typos and script interruptions.
    - T2 (30s):      Micro crashes and loop bugs.
    - T3 (300s):     5-minute session checkpoints.
    - T4 (3000s):    50-minute work shift states (full 8.3h workday span).
    - T5 (30000s):   8.3-hour multi-shift / weekend anchors.
    - T6 (300000s):  3.5-day milestones covering over a month (35+ days).
    - Up to T128:    Configurable decades scaling up to years and decades.

MULTI-TENANT PATH HASHING
  Backups incorporate a 6-character directory hash ([basename].[hash].T[tier].[ts].bak).
  Identical filenames across different project trees or webspaces never collide.

COMMANDS & WORKFLOWS
  sentinel                          Launches Interactive Guided Live-Filter Explorer.
  sentinel [filter_term]            Lists backup revisions. Filter by wildcard (*.py) or Tier (T4).
  sentinel nano <ID>                Opens the exact .bak file directly in nano (read-only view).
  sentinel view <ID>                Alias for 'sentinel nano <ID>'.
  sentinel restore <ID>             Restores revision <ID> with loop-coupling safety.
  sentinel diff <ID>                Outputs unified diff of revision <ID>.
  sentinel init [MB] [start] [end]  Creates 'sentinel_marker' (default: 5 1 4).
  sentinel markers                  Lists active marked roots with size limits and active tiers.
  sentinel repair-index             Verifies, deduplicates and repairs backup index paths.
  sentinel whatsnew                 Displays patch notes and bugfixes for current/target release.
  sentinel restart                  Restarts background service cleanly.
  sentinel service <cmd>            Manages systemd daemon: install | restart | status | stop | start.
  sentinel version                  Displays version, copyright, and license.
  sentinel help                     Displays this manual.

====================================================================================================
"""
    print(manual)

def get_terminal_page_size() -> int:
    term_size = shutil.get_terminal_size(fallback=(102, 24))
    return max(5, term_size.lines - 9)

def _matches_filename_filter(item: dict, query: str, nearest_root: str = None) -> bool:
    if not query:
        return True
    q = query.strip().lower()
    if not q:
        return True

    orig_path = item.get("orig_path", "")
    base = os.path.basename(orig_path).lower()
    tier = str(item.get("tier", "")).lower()

    # Echter Tier-Filter (z.B. "T4", "t1", "T*") ohne falsche Treffer für normales "t"
    if re.match(r"^t(\d+|\*|\?)$", q):
        if fnmatch.fnmatch(tier, q):
            return True

    wp = q if ("*" in q or "?" in q) else f"*{q}*"
    if fnmatch.fnmatch(base, wp):
        return True

    # Im Projekt-Kontext gegen den angezeigten relativen Pfad matchen (nur bei führendem '/' gegen orig_path)
    if nearest_root and is_under_root(orig_path, nearest_root) and not q.startswith("/"):
        rel_p = os.path.relpath(orig_path, nearest_root).lower()
        return fnmatch.fnmatch(rel_p, wp)

    return fnmatch.fnmatch(orig_path.lower(), wp)

def render_table(items: list, nearest_root: str, page: int = None, page_size: int = None):
    ordered = list(reversed(items))
    total_items = len(ordered)
    total_pages = 1
    current_page = 1

    if page is not None and page_size is not None and total_items > page_size:
        total_pages = (total_items + page_size - 1) // page_size
        current_page = max(1, min(page, total_pages))
        start_idx = (current_page - 1) * page_size
        visible = ordered[start_idx:start_idx + page_size]
    else:
        start_idx = 0
        visible = ordered

    id_w = max(6, max((len(f"[{it.get('id', '?')}]") for it in visible), default=6))
    size_w = max(12, max((len(f"{round((it.get('size_bytes') or 0) / 1024, 1)} KB") for it in visible), default=12))
    term_cols = shutil.get_terminal_size(fallback=(102, 24)).columns
    line_w = max(80, min(term_cols, 110))

    header = f"{CLR_GRAY}{'─' * line_w}{CLR_RESET}\n"
    header += f"{CLR_ICE}{'ID':<{id_w}} {'TIMESTAMP':<20} {'TIER':<8} {'FILE SIZE':<{size_w}} {'DIFF':<6} {'TYPE':<6} ORIGINAL PATH{CLR_RESET}\n"
    header += f"{CLR_GRAY}{'─' * line_w}{CLR_RESET}"
    print(header)

    for item in visible:
        raw_id   = f"[{item.get('id', '?')}]"
        raw_ts   = str(item.get('timestamp', ''))
        raw_tier = f"[{item.get('tier', 'T1')}]"
        raw_size = f"{round((item.get('size_bytes') or 0) / 1024, 1)} KB"
        raw_diff = "[YES]" if item.get("diff_file") else "[--]"

        display_path = item.get("orig_path", "")
        if nearest_root and is_under_root(display_path, nearest_root):
            display_path = os.path.relpath(display_path, nearest_root)
        type_icon = get_file_type_icon(display_path)

        c_id   = f"{raw_id:<{id_w}}"
        c_ts   = f"{raw_ts:<20}"
        c_tier = f"{CLR_CYAN}{raw_tier:<8}{CLR_RESET}"
        c_size = f"{raw_size:<{size_w}}"
        c_diff = f"{CLR_GREEN if item.get('diff_file') else CLR_GRAY}{raw_diff:<6}{CLR_RESET}"
        # Alle Dateityp-Icons sind visuell exakt 2 Terminal-Spalten breit (+ 4 Spaces = 6 Spalten)
        c_type = f"{type_icon}    "

        print(f"{c_id} {c_ts} {c_tier} {c_size} {c_diff} {c_type} {display_path}")

    print(f"{CLR_GRAY}{'─' * line_w}{CLR_RESET}")
    if total_pages > 1:
        end_idx = min(start_idx + len(visible), total_items)
        print(f"  {CLR_ICE}Page {current_page}/{total_pages}{CLR_RESET}  {CLR_DIM}(Showing {start_idx + 1}-{end_idx} of {total_items:,} revisions){CLR_RESET}")

def search_content_matches(pool: list, search_term: str) -> list:
    if not search_term or not os.path.exists(BACKUP_DIR):
        return []

    try:
        cmd = ["grep", "-l", "-F", "-m", "1", "--", search_term]
        bak_files = [os.path.join(BACKUP_DIR, item["bak_file"]) for item in pool if item.get("bak_file")]
        if not bak_files:
            return []

        matched_filenames = set()
        chunk_size = 2000
        for i in range(0, len(bak_files), chunk_size):
            chunk = bak_files[i:i + chunk_size]
            res = subprocess.run(cmd + chunk, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in res.stdout.splitlines():
                matched_filenames.add(os.path.basename(line.strip()))

        return [item for item in pool if item.get("bak_file") in matched_filenames]
    except Exception:
        results = []
        term_bytes = search_term.encode("utf-8", errors="ignore")
        for item in pool:
            fpath = os.path.join(BACKUP_DIR, item.get("bak_file", ""))
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "rb") as bf:
                        if term_bytes in bf.read():
                            results.append(item)
                except Exception:
                    pass
        return results

def live_as_you_type_filter(pool: list, search_mode: str, nearest_root: str = None) -> list:
    def _fallback_line_filter():
        try:
            val = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return []
        if not val:
            return list(pool)
        if search_mode == "content":
            return search_content_matches(pool, val)
        return [item for item in pool if _matches_filename_filter(item, val, nearest_root)]

    if not HAS_TERMIOS or not sys.stdin.isatty():
        return _fallback_line_filter()

    try:
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
    except Exception:
        return _fallback_line_filter()

    query = ""
    matches = list(pool)
    mode_label = "Dateiname (*)" if search_mode == "filename" else "Volltext (Inhalt)"
    page_cap = get_terminal_page_size()

    print()
    try:
        tty.setcbreak(fd)
        while True:
            if not query:
                matches = list(pool)
            else:
                if search_mode == "filename":
                    matches = [item for item in pool if _matches_filename_filter(item, query, nearest_root)]
                else:
                    if len(query) >= 3:
                        matches = search_content_matches(pool, query)
                    else:
                        matches = list(pool)

            count_color = CLR_GREEN if len(matches) <= page_cap else (CLR_YELLOW if len(matches) <= 200 else CLR_CYAN)
            extra_hint = f"  {CLR_DIM}(live ab 3 Zeichen){CLR_RESET}" if (search_mode == "content" and 0 < len(query) < 3) else ""

            status_line = f"  {CLR_ICE}[Modus: {mode_label}]{CLR_RESET}  {CLR_ICE}Funde: {count_color}{len(matches):,}{CLR_RESET}{extra_hint}  {CLR_ICE}|{CLR_RESET}  {CLR_ICE}ENTER = Anzeigen  |  ESC = Abbruch{CLR_RESET}"
            input_line  = f"  {CLR_LUM_BLUE}>{CLR_RESET} {CLR_ICE}{query}{CLR_RESET}"

            UP = chr(27) + "[1A"
            CLEAR = chr(27) + "[K"
            sys.stdout.write(UP + chr(13) + CLEAR + status_line + chr(10) + chr(13) + CLEAR + input_line)
            sys.stdout.flush()

            try:
                ch = sys.stdin.read(1)
            except (KeyboardInterrupt, OSError):
                sys.stdout.write(chr(10))
                sys.stdout.flush()
                return []

            if not ch:
                sys.stdout.write(chr(10))
                sys.stdout.flush()
                return []

            if ch in ("\r", "\n"):
                sys.stdout.write(chr(10))
                sys.stdout.flush()
                if search_mode == "content" and 0 < len(query) < 3:
                    return search_content_matches(pool, query)
                return matches

            elif ch in ("\x7f", "\x08"):
                if len(query) > 0:
                    query = query[:-1]

            elif ch in ("\x03", "\x04"):
                sys.stdout.write(chr(10))
                sys.stdout.flush()
                return []

            elif ch == "\x1b":
                # Escape-Sequenzen (z.B. Pfeiltasten) konsumieren statt Suche abzubrechen
                try:
                    if select.select([fd], [], [], 0.03)[0]:
                        while select.select([fd], [], [], 0.005)[0]:
                            if not os.read(fd, 1):
                                break
                        continue
                except OSError:
                    pass
                sys.stdout.write(chr(10))
                sys.stdout.flush()
                return []

            elif ord(ch) >= 32:
                query += ch

    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            pass

def flush_pending_local_changes():
    """Expliziter manueller Sync (lädt Marker & Tier-Stände sauber; wird von lesender CLI nicht mehr automatisch ausgelöst)."""
    global marker_targets
    cwd = os.getcwd()
    nearest_root, marker_path = find_nearest_marker(cwd)
    if not nearest_root or not os.path.exists(nearest_root):
        return

    if not marker_targets:
        marker_targets = discover_markers()
    if not tier_last_snapshot:
        hydrate_tier_last_snapshot()

    for root, dirs, files in os.walk(nearest_root):
        dirs[:] = [
            d for d in dirs
            if not is_sentinel_internal(os.path.join(root, d))
            and not os.path.islink(os.path.join(root, d))
        ]
        for f in files:
            fpath = os.path.join(root, f)
            if not is_monitored_file(fpath) or not is_regular_file(fpath):
                continue
            vpath = get_vault_path(fpath)
            if not os.path.exists(vpath) or get_sha256(fpath) != get_sha256(vpath):
                handle_file_written(fpath)

def interactive_explorer():
    check_for_updates()
    check_and_upgrade_markers()

    while True:
        cwd = os.getcwd()
        nearest_root, marker_path = find_nearest_marker(cwd)
        idx = load_index()

        div = f"{CLR_ICE}{'─' * 83}{CLR_RESET}"

        print(f"\n{div}")
        print(f" {CLR_LUM_BLUE}Shadow Sentinel v{__version__}{CLR_RESET}")
        print(f"{div}")

        if nearest_root:
            size_mb, start_t, end_t = parse_marker_file(marker_path)
            print(f"  {CLR_ICE}Context:{CLR_RESET}   {CLR_LUM_BLUE}{cwd}{CLR_RESET}")
            print(f"  {CLR_ICE}Root:{CLR_RESET}      {nearest_root} {CLR_ICE}[Limit: {size_mb} MB | Tiers: T{start_t}..T{end_t}]{CLR_RESET}")
            pool = [item for item in idx if is_under_root(item["orig_path"], nearest_root)]
        else:
            print(f"  {CLR_ICE}Context:{CLR_RESET}   {CLR_LUM_BLUE}{cwd}{CLR_RESET} {CLR_ICE}(Global Catalog){CLR_RESET}")
            pool = idx

        print(f"  {CLR_ICE}Catalog:{CLR_RESET}   {CLR_GREEN}{len(pool):,} backups tracked{CLR_RESET}")
        print(f"{div}")

        print(f"\n{CLR_ICE}Select:{CLR_RESET}")
        print(f"  {CLR_YELLOW}[1]{CLR_RESET} {CLR_ICE}Search by Filename / Path / Tier (Wildcards *.py, *conf*, T4){CLR_RESET}")
        print(f"  {CLR_YELLOW}[2]{CLR_RESET} {CLR_ICE}Search by File Content (Full-text in backups){CLR_RESET}")
        print(f"  {CLR_YELLOW}[A]{CLR_RESET} {CLR_ICE}Display all {len(pool):,} entries{CLR_RESET}")
        print(f"  {CLR_YELLOW}[Q]{CLR_RESET} {CLR_ICE}Quit{CLR_RESET}")

        try:
            choice = input(f"\n{CLR_ICE}Choice [1/2/A/Q]: {CLR_RESET}").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if choice in ("q", "quit", "exit"):
            return

        if choice == "a":
            matches = list(pool)
        else:
            search_mode = "content" if choice == "2" else "filename"
            matches = live_as_you_type_filter(pool, search_mode, nearest_root)

        if not matches:
            print(f"\n{CLR_YELLOW}No matching revisions found.{CLR_RESET}")
            return

        page_size = get_terminal_page_size()
        render_table(matches, nearest_root, page=1, page_size=page_size)
        if not action_subloop(pool, nearest_root, matches=matches, page_size=page_size):
            return

def action_subloop(pool: list, nearest_root: str, matches: list = None, page_size: int = None) -> bool:
    """Interaktive Aktionsschleife. Gibt True zurück für neue Suche, False für Beenden."""
    active_list = matches if matches is not None else pool
    p_size = page_size or get_terminal_page_size()
    total_pages = max(1, (len(active_list) + p_size - 1) // p_size)
    cur_page = 1

    while True:
        paging_hint = f" | {CLR_CYAN}[P]rev/[M]ore{CLR_RESET}" if total_pages > 1 else ""
        prompt = f"\n{CLR_ICE}Action: {CLR_CYAN}[R]estore <ID>{CLR_RESET} | {CLR_CYAN}[D]iff <ID>{CLR_RESET} | {CLR_CYAN}[V]iew/Nano <ID>{CLR_RESET}{paging_hint} | {CLR_CYAN}[N]ew Search{CLR_RESET} | {CLR_CYAN}[Q]uit{CLR_RESET} -> "
        try:
            action_line = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if not action_line:
            continue

        parts = action_line.split()
        cmd_char = parts[0].lower()
        arg_id = parts[1] if len(parts) > 1 else None

        if cmd_char in ("q", "quit", "exit"):
            return False

        if cmd_char in ("n", "new", "f", "filter", "s", "search"):
            return True

        if total_pages > 1 and cmd_char in ("m", "more", "next", ">", "+"):
            if cur_page < total_pages:
                cur_page += 1
                render_table(active_list, nearest_root, page=cur_page, page_size=p_size)
            else:
                print(f"{CLR_GRAY}Already on last page ({cur_page}/{total_pages}).{CLR_RESET}")
            continue

        if total_pages > 1 and cmd_char in ("p", "prev", "<", "-"):
            if cur_page > 1:
                cur_page -= 1
                render_table(active_list, nearest_root, page=cur_page, page_size=p_size)
            else:
                print(f"{CLR_GRAY}Already on first page (1/{total_pages}).{CLR_RESET}")
            continue

        if cmd_char in ("r", "restore"):
            if not arg_id:
                try:
                    arg_id = input(f"{CLR_ICE}Enter ID to restore: {CLR_RESET}").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return False
            execute_restore(arg_id, pool)
        elif cmd_char in ("d", "diff"):
            if not arg_id:
                try:
                    arg_id = input(f"{CLR_ICE}Enter ID for diff: {CLR_RESET}").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return False
            execute_diff(arg_id)
        elif cmd_char in ("v", "view", "nano"):
            if not arg_id:
                try:
                    arg_id = input(f"{CLR_ICE}Enter ID for nano view: {CLR_RESET}").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return False
            execute_view(arg_id)
        else:
            print(f"{CLR_YELLOW}Unknown action. Enter r <ID>, d <ID>, v <ID>, n (new search), or q.{CLR_RESET}")

def execute_restore(target_id: str, context_pool=None, force_yes: bool = False):
    found = None
    if context_pool:
        found = next((item for item in context_pool if str(item.get("id")) == str(target_id)), None)
    if not found:
        idx = load_index()
        found = next((item for item in idx if str(item.get("id")) == str(target_id)), None)

    if not found:
        print(f"{CLR_YELLOW}[ERROR] Revision ID {target_id} nicht gefunden.{CLR_RESET}")
        return False

    bak_file = found.get("bak_file", "")
    bak_path = resolve_bak_path(bak_file)
    orig_path = found.get("orig_path", "")

    if not os.path.exists(bak_path):
        print(f"{CLR_YELLOW}[ERROR] Backup-Datei fehlt: {bak_path}{CLR_RESET}")
        return False

    # Sicherheits-Sperre 1: Niemals unaufgelöste oder relative Pfade überschreiben
    if found.get("path_unresolved") or not orig_path or orig_path.startswith("<UNRESOLVED:") or not os.path.isabs(orig_path):
        print(f"{CLR_YELLOW}[SAFETY BLOCK] Originalpfad für ID {target_id} ist nicht eindeutig aufgelöst: {orig_path}{CLR_RESET}")
        print(f"{CLR_ICE}  Backup-Datei liegt sicher unter: {bak_path}{CLR_RESET}")
        print(f"{CLR_ICE}  Führe 'sentinel repair-index' aus oder kopiere die .bak-Datei manuell.{CLR_RESET}")
        return False

    # Sicherheits-Sperre 2: Strikte Verifikation des 6-stelligen Verzeichnis-Hashs
    parsed = _parse_bak_filename(bak_file)
    if parsed:
        orig_name, phash, _, _, _ = parsed
        if os.path.basename(orig_path) != orig_name:
            print(f"{CLR_YELLOW}[SAFETY BLOCK] Dateiname passt nicht zum Zielpfad ({orig_name} != {os.path.basename(orig_path)})!{CLR_RESET}")
            return False
        if phash:
            expected_hash = get_path_hash(orig_path)
            if phash != expected_hash:
                print(f"{CLR_YELLOW}[SAFETY BLOCK] Verzeichnis-Hash-Konflikt für ID {target_id}!{CLR_RESET}")
                print(f"  Index-Ziel:   {orig_path} (Hash: {expected_hash})")
                print(f"  Backup-Datei: {bak_file} (Hash: {phash})")
                print(f"{CLR_ICE}  Wiederherstellung blockiert! Bitte 'sentinel repair-index' ausführen.{CLR_RESET}")
                return False

    print(f"\n{CLR_ICE}Bestätigung zur Wiederherstellung:{CLR_RESET}")
    print(f"  {CLR_ICE}Ziel-Datei:{CLR_RESET}   {CLR_CYAN}{orig_path}{CLR_RESET}")
    print(f"  {CLR_ICE}Quelle-Stand:{CLR_RESET} {bak_file} ({found.get('timestamp')})")
    if not force_yes:
        try:
            ans = input(f"{CLR_YELLOW}Wirklich wiederherstellen? [y/N]: {CLR_RESET}").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{CLR_GRAY}[ABBRUCH] Wiederherstellung abgebrochen.{CLR_RESET}\n")
            return False
        if ans not in ("y", "yes", "ja"):
            print(f"{CLR_GRAY}[ABBRUCH] Wiederherstellung abgebrochen.{CLR_RESET}\n")
            return False

    # Passendes Start-Tier aus dem nächsten Marker bestimmen (Fallback T1)
    restore_tier_num = DEFAULT_START_TIER
    _, nearest_mpath = find_nearest_marker(os.path.dirname(orig_path))
    if nearest_mpath:
        _, restore_tier_num, _ = parse_marker_file(nearest_mpath)
    tier_tag = f"T{restore_tier_num}"

    # Garantiertes Pre-Restore-Safety-Backup (unabhängig vom Tier-Intervall)
    pre_restore_id = None
    if is_regular_file(orig_path) and get_sha256(orig_path) != get_sha256(bak_path):
        try:
            ph = get_path_hash(orig_path)
            bname = os.path.basename(orig_path)
            offset_sec = 0
            while True:
                ts_try = time.strftime("%Y%m%d_%H%M%S", time.localtime(time.time() + offset_sec))
                pre_name = f"{bname}.{ph}.{tier_tag}.{ts_try}.bak"
                pre_path = os.path.join(BACKUP_DIR, pre_name)
                if not os.path.exists(pre_path):
                    break
                offset_sec += 1
            atomic_copy_file(orig_path, pre_path, touch_mtime=True)

            pre_diff_name = ""
            if not is_binary_file(orig_path) and not is_binary_file(bak_path):
                try:
                    with open(orig_path, "r", encoding="utf-8", errors="replace") as fo, \
                         open(bak_path, "r", encoding="utf-8", errors="replace") as fn:
                        d_lines = list(difflib.unified_diff(
                            fo.readlines(), fn.readlines(),
                            fromfile=f"PRE-RESTORE: {orig_path}",
                            tofile=f"RESTORED[{target_id}]: {orig_path}",
                            lineterm="\n"
                        ))
                    if d_lines:
                        cand_diff = pre_name[:-4] + ".diff"
                        with open(os.path.join(BACKUP_DIR, cand_diff), "w", encoding="utf-8") as df:
                            df.write(f"=== AUTO-DIFF ({tier_tag}): {orig_path} ===\n")
                            df.write(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')} | Event: Loop-Coupled Pre-Restore Safety\n\n")
                            df.writelines(d_lines)
                        pre_diff_name = cand_diff
                except OSError:
                    pre_diff_name = ""

            pre_restore_id = record_backup(
                orig_path, pre_name, pre_diff_name, os.path.getsize(pre_path), tier_tag,
                protect_bak=bak_file
            )
        except OSError as e:
            print(f"{CLR_YELLOW}[WARN] Pre-Restore-Sicherung fehlgeschlagen: {e}{CLR_RESET}")

    try:
        os.makedirs(os.path.dirname(orig_path), exist_ok=True)
        atomic_copy_file(bak_path, orig_path, preserve_dst_mode=True, touch_mtime=True)
    except OSError as e:
        print(f"{CLR_YELLOW}[ERROR] Wiederherstellung nach {orig_path} fehlgeschlagen: {e}{CLR_RESET}")
        return False
    try:
        atomic_copy_file(orig_path, get_vault_path(orig_path), touch_mtime=False)
        register_dir_hash(orig_path)
    except OSError:
        pass

    print(f"\n{CLR_GREEN}[SUCCESS] Revision {target_id} wiederhergestellt nach:{CLR_RESET}\n  -> {orig_path}")
    if pre_restore_id is not None:
        print(f"{CLR_CYAN}[SAFETY] Vorheriger Stand garantiert gesichert als Revision [{pre_restore_id}]!{CLR_RESET}\n")
    else:
        print(f"{CLR_CYAN}[SAFETY] Loop-coupling active: Zielzustand identisch oder neu angelegt.{CLR_RESET}\n")
    return True

def execute_diff(target_id: str) -> bool:
    idx = load_index()
    found = next((item for item in idx if str(item.get("id")) == str(target_id)), None)
    if not found:
        print(f"{CLR_YELLOW}[ERROR] Revision ID {target_id} nicht gefunden.{CLR_RESET}")
        return False

    use_color = sys.stdout.isatty()
    diff_file = found.get("diff_file", "")
    if diff_file:
        diff_path = os.path.join(BACKUP_DIR, diff_file)
        if os.path.exists(diff_path):
            with open(diff_path, "r", encoding="utf-8", errors="replace") as df:
                text = df.read()
            if use_color:
                print(f"{CLR_CYAN}{text}{CLR_RESET}")
            else:
                sys.stdout.write(text)
            return True

    # Fallback: On-the-fly Unified-Diff zwischen .bak und aktueller Datei auf Platte
    bak_path = resolve_bak_path(found.get("bak_file", ""))
    orig_path = found.get("orig_path", "")
    if os.path.isfile(bak_path) and orig_path and os.path.isfile(orig_path):
        if is_binary_file(bak_path) or is_binary_file(orig_path):
            print(f"{CLR_YELLOW}[INFO] Binärdatei – kein Text-Diff für ID {target_id} verfügbar.{CLR_RESET}")
            return True
        try:
            with open(bak_path, "r", encoding="utf-8", errors="replace") as fo, \
                 open(orig_path, "r", encoding="utf-8", errors="replace") as fn:
                d_lines = list(difflib.unified_diff(
                    fo.readlines(), fn.readlines(),
                    fromfile=f"BACKUP[{target_id}]: {orig_path}",
                    tofile=f"CURRENT: {orig_path}",
                    lineterm="\n"
                ))
            if not d_lines:
                print(f"{CLR_ICE}[INFO] Revision [{target_id}] ist identisch mit der aktuellen Datei: {orig_path}{CLR_RESET}")
                return True
            out = "".join(d_lines)
            if use_color:
                print(f"{CLR_CYAN}{out}{CLR_RESET}")
            else:
                sys.stdout.write(out)
            return True
        except OSError as e:
            print(f"{CLR_YELLOW}[ERROR] Diff konnte nicht berechnet werden: {e}{CLR_RESET}")
            return False

    print(f"{CLR_YELLOW}[INFO] Kein Diff für ID {target_id} vorhanden.{CLR_RESET}")
    return True

def execute_view(target_id: str) -> bool:
    idx = load_index()
    found = next((item for item in idx if str(item.get("id")) == str(target_id)), None)
    if not found:
        print(f"{CLR_YELLOW}[ERROR] Revision ID {target_id} not found.{CLR_RESET}")
        return False
    bak_path = resolve_bak_path(found["bak_file"])
    print(f"{CLR_CYAN}[NANO] Opening revision [{target_id}]: {found['bak_file']} (read-only)...{CLR_RESET}")
    open_in_nano(bak_path)
    return True

def _cli_dispatch(args: list):
    if not args:
        if sys.stdin.isatty():
            interactive_explorer()
            return
        else:
            args = ["list"]

    cmd = args[0]

    if cmd in ("restart", "--restart", "-restart"):
        manage_service("restart")
        return

    if cmd in ("status", "--status", "-status"):
        manage_service("status")
        return

    if cmd in ("stop", "--stop", "-stop"):
        manage_service("stop")
        return

    if cmd in ("start", "--start", "-start"):
        manage_service("start")
        return

    if cmd in ("whatsnew", "changes", "changelog"):
        ver_arg = args[1] if len(args) > 1 else None
        show_whats_new(ver_arg)
        return

    if cmd in ("version", "--version", "-v"):
        print_version()
        return

    if cmd in ("help", "--help", "-h"):
        show_help()
        return

    if cmd in ("daemon", "--daemon", "run"):
        run_daemon()
        return

    if cmd == "service":
        subaction = args[1] if len(args) > 1 else "status"
        manage_service(subaction)
        return

    if cmd == "repair-index":
        st = repair_index()
        print(f"{CLR_GREEN}[REPAIR-INDEX] Prüfung abgeschlossen:{CLR_RESET}")
        print(f"  Gesamteinträge:        {st['total_entries']}")
        print(f"  Reparierte Pfade:      {st['repaired_paths']}")
        print(f"  Entfernte Duplikate:   {st['removed_duplicates']}")
        print(f"  Entfernte Fehl-Links:  {st['removed_missing']}")
        print(f"  Neu indexierte Backups:{st['added_unindexed']}")
        print(f"  Unaufgelöste Pfade:    {st['unresolved_paths']}")
        return

    if cmd == "init":
        try:
            limit_val = int(float(args[1])) if len(args) > 1 else DEFAULT_MAX_FILE_MB
            if len(args) == 3:
                start_val = DEFAULT_START_TIER
                end_val = int(args[2])
            elif len(args) >= 4:
                start_val = int(args[2])
                end_val = int(args[3])
            else:
                start_val = DEFAULT_START_TIER
                end_val = DEFAULT_END_TIER
            if limit_val <= 0:
                raise ValueError("max_size_mb must be > 0")
            if not (1 <= start_val <= MAX_ALLOWED_TIERS and 1 <= end_val <= MAX_ALLOWED_TIERS):
                raise ValueError(f"tiers must be between 1 and {MAX_ALLOWED_TIERS}")
            if start_val > end_val:
                start_val, end_val = end_val, start_val
        except ValueError as e:
            print(f"{CLR_YELLOW}[ERROR] Invalid init parameters ({e}). Usage: sentinel init [MB] [start_tier] [end_tier]{CLR_RESET}")
            sys.exit(1)

        mfile = os.path.join(os.getcwd(), "sentinel_marker")
        with open(mfile, "w", encoding="utf-8") as f:
            f.write(f"{limit_val} {start_val} {end_val}\n")
        print(f"[INIT] Marker created: {mfile} (Ceiling: {limit_val} MB | Tiers: T{start_val}..T{end_val})")
        print("Reload daemon with: sentinel restart")
        return

    if cmd == "markers":
        print("\n" + "=" * 80)
        print(" SHADOW SENTINEL - ACTIVE MARKERS & CASCADE CONFIGURATION")
        print("=" * 80)
        targets = discover_markers()
        if not targets:
            print("  (No markers found. Use 'sentinel init [MB] [start] [end]' to set one)")
        for root, (max_bytes, start_t, end_t) in targets.items():
            print(f"  * {root:<40} [Ceiling: {max_bytes // (1024*1024)} MB | Tiers: T{start_t}..T{end_t}]")
        print("=" * 80 + "\n")
        return

    if cmd in ("nano", "view"):
        if len(args) < 2:
            print("Usage: sentinel nano <ID>")
            sys.exit(1)
        if not execute_view(args[1]):
            sys.exit(1)
        return

    if cmd == "diff":
        if len(args) < 2:
            print("Usage: sentinel diff <ID>")
            sys.exit(1)
        if not execute_diff(args[1]):
            sys.exit(1)
        return

    if cmd == "restore":
        if len(args) < 2:
            print("Usage: sentinel restore <ID> [--yes|-y]")
            sys.exit(1)
        force_yes = any(a in ("-y", "--yes") for a in args[2:])
        if not execute_restore(args[1], force_yes=force_yes):
            sys.exit(1)
        return

    cwd = os.getcwd()
    nearest_root, marker_path = find_nearest_marker(cwd)
    idx = load_index()

    filter_pattern = args[0] if (args and args[0] != "list") else None

    if nearest_root:
        size_mb, start_t, end_t = parse_marker_file(marker_path)
        filtered = [item for item in idx if is_under_root(item["orig_path"], nearest_root)]
    else:
        filtered = idx

    if filter_pattern:
        filtered = [item for item in filtered if _matches_filename_filter(item, filter_pattern, nearest_root)]

    if not filtered:
        print("  No revisions matched the filter.")
    else:
        render_table(filtered, nearest_root)

def cli_main():
    _install_safe_excepthook()
    try:
        _cli_dispatch(sys.argv[1:])
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, sys.stdout.fileno())
            finally:
                os.close(devnull)
        except OSError:
            pass
        sys.exit(0)
    except KeyboardInterrupt:
        try:
            print()
        except OSError:
            pass
        sys.exit(130)
    except PermissionError as e:
        print(f"{CLR_YELLOW}[ERROR] Keine Berechtigung: {e}{CLR_RESET}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    cli_main()
