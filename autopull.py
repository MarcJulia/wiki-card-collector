#!/usr/bin/env python3
"""Wiki Card Collector — pulls packs 24/7, saves collection to SQLite."""

import json
import time
import sqlite3
import hashlib
import base64
import math
import random
import urllib.request
import urllib.error
import sys
import os
import signal
import select
import termios
import tty
from datetime import datetime, timezone

# ── Load .env file ───────────────────────────────────────────────────────────

def _load_dotenv():
    """Load variables from .env file next to this script into os.environ."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value

_load_dotenv()

API_BASE = "https://wikigacha.com"
LANG = "EN"
REFILL_SECONDS = 60       # 1 pack per minute
MAX_PACKS = 10
GOLD_PACK_THRESHOLD = 10  # pulls without SR+ triggers gold pack
EXPORT_EVERY = 100        # export backup every N pulls
EXPORT_PASSWORD = os.environ.get("EXPORT_PASSWORD")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "collection.db")
EXPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "exports")

# ── HTTP helpers ──────────────────────────────────────────────────────────────

def api_post(path, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def api_get(path):
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


# ── Pack state management ─────────────────────────────────────────────────────

def init_pack_state():
    """Get a fresh signed pack state from the server."""
    resp = api_post("/api/pack", {"action": "init"})
    return resp["packState"]


def sync_pack_state(pack_state):
    """Sync pack state with server (validates signature, refills packs)."""
    resp = api_post("/api/pack", {"action": "sync", "packState": pack_state})
    return resp["packState"]


def pull_pack(pack_state, guaranteed_sr_plus=False):
    """Pull a pack. Returns (cards, new_pack_state)."""
    body = {
        "packState": pack_state,
        "guaranteedSrPlus": 1 if guaranteed_sr_plus else 0,
        "lang": LANG,
    }
    resp = api_post("/api/gacha", body)
    return resp["cards"], resp["packState"]


# ── Database ──────────────────────────────────────────────────────────────────

def init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cards (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            rarity_rank TEXT,
            quality_score REAL,
            true_attack INTEGER,
            true_defense INTEGER,
            abstract TEXT,
            flavor_text TEXT,
            image_url TEXT,
            major_category TEXT,
            minor_category TEXT,
            content_length INTEGER,
            pageviews INTEGER,
            count INTEGER DEFAULT 1,
            first_obtained_at TEXT,
            last_obtained_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pull_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pulled_at TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            rarity_rank TEXT,
            title TEXT,
            is_new INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trophies (
            id TEXT PRIMARY KEY,
            earned_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS raid_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raided_at TEXT NOT NULL,
            boss_title TEXT,
            boss_id INTEGER,
            difficulty TEXT,
            boss_max_hp INTEGER,
            damage_dealt INTEGER,
            result TEXT,
            sorties INTEGER,
            party_ids TEXT
        )
    """)
    conn.commit()
    return conn


def save_card(conn, card):
    now = datetime.now(timezone.utc).isoformat()
    existing = conn.execute("SELECT count FROM cards WHERE id = ?", (card["id"],)).fetchone()
    is_new = existing is None

    if is_new:
        conn.execute(
            """INSERT INTO cards (id, title, rarity_rank, quality_score, true_attack, true_defense,
               abstract, flavor_text, image_url, major_category, minor_category,
               content_length, pageviews, count, first_obtained_at, last_obtained_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
            (card["id"], card.get("title"), card.get("rarity_rank"), card.get("quality_score"),
             card.get("true_attack"), card.get("true_defense"), card.get("abstract"),
             card.get("flavor_text"), card.get("image_url"), card.get("major_category"),
             card.get("minor_category"), card.get("content_length"), card.get("pageviews"),
             now, now),
        )
    else:
        conn.execute(
            "UPDATE cards SET count = count + 1, last_obtained_at = ? WHERE id = ?",
            (now, card["id"]),
        )

    conn.execute(
        "INSERT INTO pull_log (pulled_at, card_id, rarity_rank, title, is_new) VALUES (?, ?, ?, ?, ?)",
        (now, card["id"], card.get("rarity_rank"), card.get("title"), int(is_new)),
    )
    return is_new


def get_stat(conn, key, default="0"):
    row = conn.execute("SELECT value FROM stats WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_stat(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO stats (key, value) VALUES (?, ?)", (key, str(value)))


# ── Trophies ──────────────────────────────────────────────────────────────────

def _is_palindrome(n):
    s = str(n)
    return len(s) > 2 and s == s[::-1]

def _is_consecutive_ascending(n):
    s = str(n)
    if len(s) < 3:
        return False
    for i in range(len(s) - 1):
        if int(s[i + 1]) - int(s[i]) != 1:
            return False
    return True

def _rarity_counts(cards):
    from collections import Counter
    return Counter(c.get("rarity_rank") for c in cards)

TROPHY_DEFS = [
    # (id, description, check_fn_type)
    # Pull count
    ("beginner_luck",  "First pull"),
    ("gacha_addict",   "10 total pulls"),
    ("routine",        "100 total pulls"),
    ("whale",          "1,000 total pulls"),
    ("leviathan",      "10,000 total pulls"),
    # Collection size
    ("collector",      "50 unique cards"),
    ("curator",        "500 unique cards"),
    ("collection_5000","5,000 unique cards"),
    # Rarity discovery
    ("shiny",          "Own an SR card"),
    ("super_rare",     "Own an SSR card"),
    ("ultra_luck",     "Own a UR card"),
    ("legend",         "Own an LR card"),
    # Duplicates
    ("dupe_2",         "Own 2 copies of a card"),
    ("dupe_3",         "Own 3 copies of a card"),
    ("dupe_5",         "Own 5 copies of a card"),
    # Elite
    ("elite",          "Own 5 distinct LR cards"),
    ("legendary_vault","Own 10 distinct LR cards"),
    # Stat-based
    ("glass_cannon",   "ATK >= 5000 & DEF <= 500"),
    ("fortress",       "DEF >= 5000 & ATK <= 500"),
    ("heavy_hitter",   "Own a card with ATK > 10,000"),
    ("iron_wall",      "Own a card with DEF > 10,000"),
    ("perfect_being",  "Own a card with Q-Score = 100"),
    ("quality_zero",   "Own a card with Q-Score = 0"),
    ("weakest",        "Own a card with ATK < 100"),
    # Single pull
    ("desire_sensor",  "Pull 5 C cards in one pack"),
    ("god_whim",       "Pull 2+ SSR/UR/LR in one pack"),
    ("double_rainbow", "Pull 2+ UR/LR in one pack"),
    ("miracle",        "Pull 2+ LR in one pack"),
    ("rainbow",        "Pull 5 different rarities"),
    ("full_house",     "Pull a full house (3+2 rarities)"),
    ("all_uc",         "Pull 5 UC cards in one pack"),
    # Collection milestones
    ("dust_collector", "1,000+ total cards & 1,000+ C cards"),
    # Secret
    ("origin",         "Own the card with ID 1"),
    ("lucky_seven",    "Own card ID 7, 77, 777, 7777, or 77777"),
    ("long_winded",    "Own a card with title >= 50 chars"),
    ("minimalist",     "Own a card with title <= 1 char"),
    ("mirror",         "Own a card with palindrome ID"),
    ("step",           "Own a card with consecutive ascending digits"),
    # Server-side (battles, raids, ads — earned in-game, imported via backup)
    ("ads",                 "Watch 5 ads"),
    ("raid_clear_1",        "Clear 1 raid"),
    ("raid_clear_3",        "Clear 3 raids"),
    ("raid_clear_5",        "Clear 5 raids"),
    ("raid_clear_10",       "Clear 10 raids"),
    ("team_grade_c_win",    "Win team battle (C grade)"),
    ("team_grade_uc_win",   "Win team battle (UC grade)"),
    ("team_grade_r_win",    "Win team battle (R grade)"),
    ("team_grade_sr_win",   "Win team battle (SR grade)"),
    ("team_grade_ssr_win",  "Win team battle (SSR grade)"),
    ("team_grade_ur_win",   "Win team battle (UR grade)"),
    ("team_grade_lr_win",   "Win team battle (LR grade)"),
]


def check_trophies(conn, total_pulls, pull_cards):
    """Check all trophies and return list of newly earned trophy IDs."""
    earned = set(r[0] for r in conn.execute("SELECT id FROM trophies").fetchall())
    newly_earned = []

    # Precompute collection stats
    unique_count = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    max_count = conn.execute("SELECT MAX(count) FROM cards").fetchone()[0] or 0

    # Rarity ownership
    def has_rarity(r):
        return conn.execute("SELECT 1 FROM cards WHERE rarity_rank = ? LIMIT 1", (r,)).fetchone() is not None

    def count_rarity(r):
        return conn.execute("SELECT COUNT(*) FROM cards WHERE rarity_rank = ?", (r,)).fetchone()[0]

    # Pull rarity distribution
    pull_rarities = _rarity_counts(pull_cards)
    pull_rarity_values = list(pull_rarities.values())
    high_pull = sum(pull_rarities.get(r, 0) for r in ("SSR", "UR", "LR"))
    ultra_pull = sum(pull_rarities.get(r, 0) for r in ("UR", "LR"))
    lr_pull = pull_rarities.get("LR", 0)

    checks = {
        # Pull count
        "beginner_luck":  lambda: total_pulls >= 1,
        "gacha_addict":   lambda: total_pulls >= 10,
        "routine":        lambda: total_pulls >= 100,
        "whale":          lambda: total_pulls >= 1000,
        "leviathan":      lambda: total_pulls >= 10000,
        # Collection size
        "collector":      lambda: unique_count >= 50,
        "curator":        lambda: unique_count >= 500,
        "collection_5000":lambda: unique_count >= 5000,
        # Rarity discovery
        "shiny":          lambda: has_rarity("SR"),
        "super_rare":     lambda: has_rarity("SSR"),
        "ultra_luck":     lambda: has_rarity("UR"),
        "legend":         lambda: has_rarity("LR"),
        # Duplicates
        "dupe_2":         lambda: max_count >= 2,
        "dupe_3":         lambda: max_count >= 3,
        "dupe_5":         lambda: max_count >= 5,
        # Elite
        "elite":          lambda: count_rarity("LR") >= 5,
        "legendary_vault":lambda: count_rarity("LR") >= 10,
        # Stat-based
        "glass_cannon":   lambda: conn.execute(
            "SELECT 1 FROM cards WHERE true_attack >= 5000 AND true_defense <= 500 LIMIT 1").fetchone() is not None,
        "fortress":       lambda: conn.execute(
            "SELECT 1 FROM cards WHERE true_defense >= 5000 AND true_attack <= 500 LIMIT 1").fetchone() is not None,
        "heavy_hitter":   lambda: conn.execute(
            "SELECT 1 FROM cards WHERE true_attack > 10000 LIMIT 1").fetchone() is not None,
        "iron_wall":      lambda: conn.execute(
            "SELECT 1 FROM cards WHERE true_defense > 10000 LIMIT 1").fetchone() is not None,
        "perfect_being":  lambda: conn.execute(
            "SELECT 1 FROM cards WHERE ROUND(quality_score) = 100 LIMIT 1").fetchone() is not None,
        "quality_zero":   lambda: conn.execute(
            "SELECT 1 FROM cards WHERE quality_score = 0 LIMIT 1").fetchone() is not None,
        "weakest":        lambda: conn.execute(
            "SELECT 1 FROM cards WHERE true_attack < 100 LIMIT 1").fetchone() is not None,
        # Single pull
        "desire_sensor":  lambda: pull_rarities.get("C", 0) == 5,
        "god_whim":       lambda: high_pull >= 2,
        "double_rainbow": lambda: ultra_pull >= 2,
        "miracle":        lambda: lr_pull >= 2,
        "rainbow":        lambda: len(pull_rarities) >= 5,
        "full_house":     lambda: sorted(pull_rarity_values) == [2, 3],
        "all_uc":         lambda: pull_rarities.get("UC", 0) == 5,
        # Dust collector
        "dust_collector": lambda: (
            (conn.execute("SELECT SUM(count) FROM cards").fetchone()[0] or 0) >= 1000
            and (conn.execute("SELECT SUM(count) FROM cards WHERE rarity_rank = 'C'").fetchone()[0] or 0) >= 1000
        ),
        # Secret
        "origin":         lambda: conn.execute(
            "SELECT 1 FROM cards WHERE id = 1 LIMIT 1").fetchone() is not None,
        "lucky_seven":    lambda: conn.execute(
            "SELECT 1 FROM cards WHERE id IN (7, 77, 777, 7777, 77777) LIMIT 1").fetchone() is not None,
        "long_winded":    lambda: conn.execute(
            "SELECT 1 FROM cards WHERE LENGTH(title) >= 50 LIMIT 1").fetchone() is not None,
        "minimalist":     lambda: conn.execute(
            "SELECT 1 FROM cards WHERE LENGTH(title) <= 1 LIMIT 1").fetchone() is not None,
        "mirror":         lambda: any(
            _is_palindrome(r[0]) for r in conn.execute("SELECT id FROM cards").fetchall()),
        "step":           lambda: any(
            _is_consecutive_ascending(r[0]) for r in conn.execute("SELECT id FROM cards").fetchall()),
    }

    now = datetime.now(timezone.utc).isoformat()
    for trophy_id, check_fn in checks.items():
        if trophy_id not in earned:
            try:
                if check_fn():
                    conn.execute(
                        "INSERT OR IGNORE INTO trophies (id, earned_at) VALUES (?, ?)",
                        (trophy_id, now),
                    )
                    newly_earned.append(trophy_id)
            except Exception:
                pass

    return newly_earned


def get_trophy_description(trophy_id):
    for tid, desc in TROPHY_DEFS:
        if tid == trophy_id:
            return desc
    return ""


# ── Raid Battle ───────────────────────────────────────────────────────────────

def fetch_raid_boss():
    """Fetch today's raid boss from the API."""
    return api_post("/api/battle/raid-boss", {"lang": LANG})


def raid_unit_hp(defense):
    return 3000 + max(0, int(defense))


def raid_party_damage(attack, boss_def):
    """Party unit -> boss damage (lg formula)."""
    a = max(0, int(attack))
    d = max(1, int(boss_def))
    bonus = 0.28 * max(0, a - 10000)
    return max(100, int(100 + 2600 * math.pow(a / (a + 1.1 * d), 2.25) + bonus))


def raid_boss_damage(boss_atk, unit_def):
    """Boss AOE -> single unit damage (lx formula)."""
    a = max(0, int(boss_atk))
    d = max(0, int(unit_def))
    s = a / max(1, a + 1.8 * d)
    return max(450, int(0.24 * a * (0.9 + 0.8 * s) + 600 + 0.45 * max(0, 7000 - d) - 0.4 * max(0, d - 12000)))


def simulate_raid(party_cards, boss_stats):
    """Simulate a full raid battle. Returns (result, total_damage, sorties, log)."""
    boss_hp = boss_stats["maxHp"]
    boss_max_hp = boss_hp
    boss_atk = boss_stats["attack"]
    boss_def = boss_stats["defense"]
    total_damage = 0
    sorties = 0
    log = []

    while boss_hp > 0:
        sorties += 1
        # Init party for this sortie
        units = []
        for c in party_cards:
            hp = raid_unit_hp(c["true_defense"])
            units.append({"title": c["title"], "atk": c["true_attack"], "def": c["true_defense"],
                          "hp": hp, "max_hp": hp, "alive": True})

        sortie_log = []
        for turn in range(1, 11):  # max 10 turns per sortie
            # Boss AOE
            alive_units = [u for u in units if u["alive"]]
            if not alive_units:
                break
            for u in alive_units:
                variance = random.uniform(0.94, 1.07)
                dmg = int(raid_boss_damage(boss_atk, u["def"]) * variance)
                u["hp"] -= dmg
                if u["hp"] <= 0:
                    u["hp"] = 0
                    u["alive"] = False

            # Surviving units attack boss
            alive_units = [u for u in units if u["alive"]]
            if not alive_units:
                sortie_log.append(f"    Turn {turn}: Party wiped!")
                break

            turn_dmg = 0
            for u in alive_units:
                variance = random.uniform(0.95, 1.06)
                dmg = int(raid_party_damage(u["atk"], boss_def) * variance)
                boss_hp -= dmg
                turn_dmg += dmg
                total_damage += dmg

            alive_count = len(alive_units)
            sortie_log.append(f"    Turn {turn}: {alive_count} alive | dealt {turn_dmg:,} dmg | boss HP: {max(0, boss_hp):,}/{boss_max_hp:,}")

            if boss_hp <= 0:
                sortie_log.append(f"    🎉 Boss defeated!")
                break

        log.append((sorties, sortie_log))

        if boss_hp <= 0:
            break

        # Check if party wiped
        if not any(u["alive"] for u in units):
            log.append((sorties, [f"    Party down — sortie {sorties} ended"]))
            # Continue with fresh party next sortie
            continue

    result = "boss_down" if boss_hp <= 0 else "party_down"
    return result, total_damage, sorties, log


def pick_raid_party(conn, used_copies=None, n=10):
    """Pick top N cards by ATK+DEF, excluding cards already used beyond their copy count."""
    rows = conn.execute(
        "SELECT id, title, true_attack, true_defense, rarity_rank, count FROM cards ORDER BY (true_attack + true_defense) DESC"
    ).fetchall()
    party = []
    for r in rows:
        if len(party) >= n:
            break
        card_id = str(r[0])
        available = r[5]  # copies owned
        used = (used_copies or {}).get(card_id, 0)
        if available > used:
            party.append({"id": r[0], "title": r[1], "true_attack": r[2], "true_defense": r[3], "rarity_rank": r[4]})
    return party


def run_raid(conn):
    """Simulate raid and recommend best parties to use in the browser."""
    print(f"\n  ⚔️  {BOLD}RAID ADVISOR{RESET}")
    print(f"  Fetching today's boss...")

    try:
        raid_data = fetch_raid_boss()
    except Exception as e:
        print(f"  ❌ Failed to fetch raid boss: {e}")
        return

    boss_card = raid_data["boss"]
    boss_stats = raid_data["stats"]
    difficulty = raid_data["difficulty"]

    print(f"  Boss: {BOLD}{boss_card['title']}{RESET} ({boss_card['rarity_rank']})")
    print(f"  Difficulty: {difficulty} | HP: {boss_stats['maxHp']:,} | ATK: {boss_stats['attack']:,} | DEF: {boss_stats['defense']:,}")
    print(f"  Boss starting HP: {boss_stats['maxHp']:,}")

    # Get all cards sorted by power
    rows = conn.execute(
        "SELECT id, title, true_attack, true_defense, rarity_rank, count FROM cards ORDER BY (true_attack + true_defense) DESC"
    ).fetchall()
    all_cards = [{"id": r[0], "title": r[1], "true_attack": r[2], "true_defense": r[3], "rarity_rank": r[4], "count": r[5]} for r in rows]

    # Build sortie parties (10 cards each, no reuse unless dupes)
    used_copies = {}
    sortie_num = 0
    remaining_hp = boss_stats["maxHp"]

    print(f"\n  {'═' * 58}")
    print(f"  {BOLD}RAID: {boss_card['title']}{RESET} ({boss_card['rarity_rank']}) [{difficulty}]")
    print(f"  HP: {boss_stats['maxHp']:,} | ATK: {boss_stats['attack']:,} | DEF: {boss_stats['defense']:,}")
    print(f"  {'═' * 58}")

    while remaining_hp > 0:
        # Pick next party
        party = []
        for c in all_cards:
            if len(party) >= 10:
                break
            cid = str(c["id"])
            available = c["count"]
            used = used_copies.get(cid, 0)
            if available > used:
                party.append(c)

        if len(party) < 5:
            print(f"\n  ⚠️  Not enough unused cards left. Need 5, have {len(party)}.")
            break

        sortie_num += 1

        # Simulate this sortie
        sortie_stats = dict(boss_stats)
        sortie_stats["maxHp"] = remaining_hp
        result, damage, _, _ = simulate_raid(party, sortie_stats)

        # Mark cards as used
        for c in party:
            cid = str(c["id"])
            used_copies[cid] = used_copies.get(cid, 0) + 1

        remaining_hp = max(0, remaining_hp - damage)

        # Display party recommendation
        print(f"\n  {'─' * 58}")
        print(f"  {BOLD}Sortie #{sortie_num}{RESET} — est. damage: {damage:,}")
        print(f"  {'─' * 58}")
        for i, c in enumerate(party, 1):
            r = c["rarity_rank"]
            print(f"  {i:>2}. {colorize(r, f'[{r:>3}]')} {c['title'][:42]:<42} ATK:{c['true_attack']:>5} DEF:{c['true_defense']:>5}")

        if remaining_hp <= 0:
            print(f"\n  ✅ {BOLD}Boss should go down this sortie!{RESET}")
        else:
            print(f"\n  Boss HP after: ~{remaining_hp:,}/{boss_stats['maxHp']:,}")

    print(f"\n  {'═' * 58}")
    print(f"  Total sorties needed: ~{sortie_num}")
    print(f"  Go use these parties in the browser!")
    print(f"  {'═' * 58}")
    # Force export so user can import into browser for the raid
    try:
        filepath, card_count = export_backup(conn, None, 0, int(get_stat(conn, "total_pulls", "0")))
        print(f"  💾 Exported backup ({card_count} cards) → {os.path.basename(filepath)}")
    except Exception as e:
        print(f"  ⚠️  Export failed: {e}")

    print(f"  ⏸  Paused — Boss: {BOLD}{boss_card['title']}{RESET} ({difficulty}). Press 'r' to resume.")
    while True:
        if select.select([sys.stdin], [], [], 1.0)[0]:
            key = sys.stdin.read(1)
            if key.lower() == "r":
                break
    print(f"  ▶  Resuming pulls...\n")


def check_stdin():
    """Non-blocking check if a key was pressed. Returns the key or None."""
    if select.select([sys.stdin], [], [], 0)[0]:
        return sys.stdin.read(1)
    return None


# ── Display ───────────────────────────────────────────────────────────────────

RARITY_COLORS = {
    "LR": "\033[95m",  # magenta
    "UR": "\033[93m",  # yellow
    "SSR": "\033[91m", # red
    "SR": "\033[96m",  # cyan
    "R": "\033[94m",   # blue
    "UC": "\033[92m",  # green
    "C": "\033[37m",   # white
}
RESET = "\033[0m"
BOLD = "\033[1m"
HEADER_LINES = 6  # lines reserved for the fixed header


def colorize(rarity, text):
    color = RARITY_COLORS.get(rarity, "")
    return f"{color}{text}{RESET}"


def countdown(seconds, label="Waiting"):
    """Show a live countdown timer. Returns 'r' if raid requested, None otherwise."""
    for remaining in range(seconds, 0, -1):
        sys.stdout.write(f"\r  ⏳ {label}... {remaining}s  [r=raid]   ")
        sys.stdout.flush()
        # Check for keypress during each second
        if select.select([sys.stdin], [], [], 1.0)[0]:
            key = sys.stdin.read(1)
            sys.stdout.write("\r" + " " * 60 + "\r")
            sys.stdout.flush()
            if key.lower() == "r":
                return "r"
    sys.stdout.write("\r" + " " * 60 + "\r")
    sys.stdout.flush()
    return None


def get_terminal_height():
    try:
        return os.get_terminal_size().lines
    except OSError:
        return 40


def setup_scroll_region():
    """Clear screen, set scroll region below the fixed header."""
    h = get_terminal_height()
    sys.stdout.write("\033[2J")        # clear screen
    sys.stdout.write("\033[H")         # move to top
    sys.stdout.write(f"\033[{HEADER_LINES + 1};{h}r")  # scroll region: line 6 to bottom
    sys.stdout.write(f"\033[{HEADER_LINES + 1};1H")     # move cursor to scroll region
    sys.stdout.flush()


def restore_terminal():
    """Reset scroll region to full terminal."""
    h = get_terminal_height()
    sys.stdout.write(f"\033[1;{h}r")   # reset scroll region
    sys.stdout.write(f"\033[{h};1H")   # move to bottom
    sys.stdout.write("\n")
    sys.stdout.flush()


def update_header(conn, white_streak, pack_state):
    """Update the fixed header at the top without disturbing the scroll area."""
    total_pulls = int(get_stat(conn, "total_pulls", "0"))
    unique = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    rarity_order = ["LR", "UR", "SSR", "SR", "R", "UC", "C"]
    by_rarity = conn.execute(
        "SELECT rarity_rank, COUNT(*) FROM cards GROUP BY rarity_rank"
    ).fetchall()
    rarity_map = dict(by_rarity)
    rarity_str = " | ".join(
        f"{colorize(r, r)}:{rarity_map[r]}" for r in rarity_order if r in rarity_map
    )
    balance = pack_state.get("balance", "?") if pack_state else "?"
    gold_in = max(0, GOLD_PACK_THRESHOLD - white_streak)

    sys.stdout.write("\033[s")         # save cursor position
    sys.stdout.write("\033[1;1H")      # move to top-left
    sys.stdout.write("\033[K")
    sys.stdout.write(f"  {BOLD}Wiki Card Collector{RESET}\n")
    sys.stdout.write("\033[K")
    sys.stdout.write(f"  📊 Collection: {BOLD}{unique}{RESET} unique cards | {BOLD}{total_pulls}{RESET} total pulls\n")
    sys.stdout.write("\033[K")
    sys.stdout.write(f"  {rarity_str}\n")
    trophy_count = conn.execute("SELECT COUNT(*) FROM trophies").fetchone()[0]
    trophy_total = len(TROPHY_DEFS)
    sys.stdout.write("\033[K")
    sys.stdout.write(f"  📦 Packs: {balance} | Gold in: {gold_in} pulls | 🏆 Trophies: {trophy_count}/{trophy_total}\n")
    sys.stdout.write("\033[K")
    sys.stdout.write(f"{'─' * 60}\n")
    sys.stdout.write("\033[u")         # restore cursor position
    sys.stdout.flush()


def print_pack(cards, pack_num, total_pulls, new_flags, conn=None):
    now = datetime.now().strftime("%H:%M:%S")
    print(f"\n{'─' * 60}")
    print(f"  Pack #{pack_num} | Total pulls: {total_pulls} | {now}")
    print(f"{'─' * 60}")
    for i, card in enumerate(cards):
        rarity = card.get("rarity_rank", "?")
        title = card.get("title", "Unknown")[:45]
        atk = card.get("true_attack", 0)
        defe = card.get("true_defense", 0)
        new = " ★NEW" if new_flags[i] else ""
        line = f"  {colorize(rarity, f'[{rarity:>3}]')} {title:<45} ATK:{atk:>5} DEF:{defe:>5}{BOLD}{new}{RESET}"
        print(line)

    # Show best pulls (UR+) from pull_log, most recent first
    if conn:
        best = conn.execute(
            """SELECT p.card_id, p.rarity_rank, p.title, c.true_attack, c.true_defense
               FROM pull_log p LEFT JOIN cards c ON p.card_id = c.id
               WHERE p.rarity_rank IN ('UR', 'LR')
               ORDER BY p.id DESC LIMIT 10"""
        ).fetchall()
        if best:
            print(f"  {'─' * 50}")
            print(f"  {BOLD}Best pulls (UR+){RESET}")
            for card_id, rarity, title, atk, defe in best:
                title = (title or "?")[:42]
                print(f"    {colorize(rarity, f'[{rarity:>3}]')} {title:<42} ATK:{atk or 0:>5} DEF:{defe or 0:>5}")


# ── Import backup ─────────────────────────────────────────────────────────────

def find_latest_backup():
    """Find the most recent .wgbak.json file in workspace and exports dir."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = []

    # Check workspace root
    for f in os.listdir(script_dir):
        if f.endswith(".wgbak.json") or f.endswith(".wgbak"):
            candidates.append(os.path.join(script_dir, f))

    # Check exports dir
    if os.path.isdir(EXPORT_DIR):
        for f in os.listdir(EXPORT_DIR):
            if f.endswith(".wgbak.json") or f.endswith(".wgbak"):
                candidates.append(os.path.join(EXPORT_DIR, f))

    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def decrypt_backup(filepath, password):
    """Decrypt a .wgbak.json file and return the parsed JSON data."""
    if not password:
        raise ValueError("EXPORT_PASSWORD not set — add it to .env or environment")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    with open(filepath, "r") as f:
        encrypted = json.load(f)

    salt = base64.b64decode(encrypted["kdf"]["salt"])
    iv = base64.b64decode(encrypted["cipher"]["iv"])
    ciphertext = base64.b64decode(encrypted["ciphertext"])
    iterations = encrypted["kdf"]["iterations"]

    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, dklen=32)
    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(iv, ciphertext, None)
    return json.loads(plaintext.decode("utf-8"))


def import_backup(conn, backup_data):
    """Import cards and user_data from a decrypted backup into the database."""
    now = datetime.now(timezone.utc).isoformat()
    imported = 0
    updated = 0

    for card in backup_data.get("cards_en", []):
        existing = conn.execute("SELECT count FROM cards WHERE id = ?", (card["id"],)).fetchone()

        # Convert timestamp to ISO
        obtained_at = now
        if card.get("first_obtained_at"):
            try:
                obtained_at = datetime.fromtimestamp(
                    card["first_obtained_at"] / 1000, tz=timezone.utc
                ).isoformat()
            except (ValueError, OSError):
                pass

        if existing is None:
            conn.execute(
                """INSERT INTO cards (id, title, rarity_rank, quality_score, true_attack, true_defense,
                   abstract, flavor_text, image_url, major_category, minor_category,
                   content_length, pageviews, count, first_obtained_at, last_obtained_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (card["id"], card.get("title"), card.get("rarity_rank"), card.get("quality_score"),
                 card.get("true_attack"), card.get("true_defense"), card.get("abstract"),
                 card.get("flavor_text"), card.get("image_url"), card.get("major_category"),
                 card.get("minor_category"), card.get("content_length"), card.get("pageviews"),
                 card.get("count", 1), obtained_at, now),
            )
            imported += 1
        else:
            # Keep the higher count
            new_count = max(existing[0], card.get("count", 1))
            conn.execute(
                "UPDATE cards SET count = ? WHERE id = ?",
                (new_count, card["id"]),
            )
            updated += 1

    # Restore user stats
    pack_state = None
    white_streak = 0
    total_pulls = 0
    for item in backup_data.get("user_data", []):
        k, v = item["key"], item["value"]
        if k == "en:white_pack_streak":
            white_streak = int(v) if isinstance(v, (int, float)) else 0
        elif k == "en:stats" and isinstance(v, dict):
            total_pulls = v.get("totalPulls", 0)
        elif k == "en:pack_guard_nonce":
            if pack_state is None:
                pack_state = {}
            pack_state["nonce"] = v
        elif k == "en:pack_guard_sig":
            if pack_state is None:
                pack_state = {}
            pack_state["sig"] = v
        elif k == "en:pack_balance":
            if pack_state is None:
                pack_state = {}
            pack_state["balance"] = v
        elif k == "en:pack_last_refill_at":
            if pack_state is None:
                pack_state = {}
            pack_state["lastRefillAt"] = v
        elif k == "en:trophies" and isinstance(v, list):
            for trophy_id in v:
                conn.execute(
                    "INSERT OR IGNORE INTO trophies (id, earned_at) VALUES (?, ?)",
                    (trophy_id, now),
                )
        elif k == "en:raid_state_v1" and isinstance(v, dict):
            set_stat(conn, "raid_state_v1", json.dumps(v))

    conn.commit()
    return imported, updated, pack_state, white_streak, total_pulls


# ── Export (game-compatible .wgbak.json) ──────────────────────────────────────

def export_backup(conn, pack_state, white_streak, total_pulls):
    """Export collection as an encrypted .wgbak.json file importable by the game."""
    if not EXPORT_PASSWORD:
        raise ValueError("EXPORT_PASSWORD not set — add it to .env or environment")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    os.makedirs(EXPORT_DIR, exist_ok=True)

    # Build cards list from DB
    rows = conn.execute(
        """SELECT id, title, rarity_rank, quality_score, true_attack, true_defense,
                  abstract, flavor_text, image_url, major_category, minor_category,
                  content_length, pageviews, count, first_obtained_at
           FROM cards ORDER BY id"""
    ).fetchall()

    cards_en = []
    for r in rows:
        card = {
            "id": r[0], "title": r[1], "rarity_rank": r[2],
            "image_path": None, "image_url": r[8],
            "abstract": r[6], "flavor_text": r[7],
            "true_attack": r[4], "true_defense": r[5],
            "quality_score": r[3],
            "major_category": r[9], "minor_category": r[10],
            "server_meta_version": "2026-03-11-category-balance-v1",
            "count": r[13],
            "first_obtained_at": int(datetime.fromisoformat(r[14]).timestamp() * 1000) if r[14] else 0,
            "is_favorite": False,
        }
        cards_en.append(card)

    # Build user_data matching game format
    ps = pack_state or {}
    user_data = [
        {"key": "en:pack_balance", "value": ps.get("balance", 0)},
        {"key": "en:pack_last_refill_at", "value": ps.get("lastRefillAt", 0)},
        {"key": "en:pack_guard_nonce", "value": ps.get("nonce", "")},
        {"key": "en:pack_guard_sig", "value": ps.get("sig", "")},
        {"key": "en:white_pack_streak", "value": white_streak},
        {"key": "en:stats", "value": {"totalPulls": total_pulls, "totalAdsWatched": 0}},
        {"key": "en:gacha_result_view_mode", "value": "stack"},
        {"key": "en:trophies", "value": [r[0] for r in conn.execute("SELECT id FROM trophies").fetchall()]},
        # Raid state intentionally excluded — game validates via checksum,
        # so script-generated raid progress would reset the game's raid state.
    ]

    backup = {
        "schema": "wikigacha-idb-backup",
        "version": 1,
        "exportedAt": int(time.time() * 1000),
        "cards_jp": [],
        "cards_en": cards_en,
        "user_data": user_data,
    }

    plaintext = json.dumps(backup, ensure_ascii=False).encode("utf-8")

    # Encrypt with AES-GCM + PBKDF2 (same as the game)
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", EXPORT_PASSWORD.encode(), salt, 210000, dklen=32)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(iv, plaintext, None)

    output = {
        "format": "wikigacha-idb-backup",
        "version": 1,
        "kdf": {"name": "PBKDF2", "hash": "SHA-256", "iterations": 210000, "salt": base64.b64encode(salt).decode()},
        "cipher": {"name": "AES-GCM", "iv": base64.b64encode(iv).decode()},
        "ciphertext": base64.b64encode(ciphertext).decode(),
    }

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"wcc_backup_{ts}.wgbak.json"
    filepath = os.path.join(EXPORT_DIR, filename)
    with open(filepath, "w") as f:
        json.dump(output, f)

    # Remove old backups, keep only the latest 5
    backups = sorted(
        [os.path.join(EXPORT_DIR, f) for f in os.listdir(EXPORT_DIR) if f.startswith("wcc_backup_") and f.endswith(".wgbak.json")],
        key=os.path.getmtime,
    )
    for old in backups[:-5]:
        os.remove(old)

    return filepath, len(cards_en)


# ── Main loop ─────────────────────────────────────────────────────────────────

def main():
    print(f"{BOLD}Wiki Card Collector{RESET}")
    print(f"  Database: {DB_PATH}")
    print()

    conn = init_db(DB_PATH)

    # Import latest backup
    backup_file = find_latest_backup()
    if backup_file:
        print(f"  Found backup: {os.path.basename(backup_file)}")
        try:
            backup_data = decrypt_backup(backup_file, EXPORT_PASSWORD)
            imported, updated, bp_state, bp_streak, bp_pulls = import_backup(conn, backup_data)
            print(f"  Imported {imported} new cards, updated {updated} existing.")

            # Use backup values as baseline (DB stats override if higher)
            db_pulls = int(get_stat(conn, "total_pulls", "0"))
            total_pulls = max(db_pulls, bp_pulls)
            white_streak = int(get_stat(conn, "white_streak", str(bp_streak)))
            pack_num = int(get_stat(conn, "pack_num", "0"))

            # Try to resume pack state from backup, then sync
            pack_state = None
            saved_state = get_stat(conn, "pack_state", "")
            if saved_state:
                try:
                    pack_state = json.loads(saved_state)
                    pack_state = sync_pack_state(pack_state)
                    print("  Resumed pack state from DB.")
                except Exception:
                    pack_state = None

            if pack_state is None and bp_state and bp_state.get("nonce"):
                try:
                    pack_state = sync_pack_state(bp_state)
                    print("  Resumed pack state from backup.")
                except Exception:
                    pack_state = None

            if pack_state is None:
                pack_state = init_pack_state()
                print("  Initialized fresh pack state.")

        except Exception as e:
            print(f"  ⚠️  Failed to import backup: {e}")
            pack_state = init_pack_state()
            white_streak = 0
            total_pulls = 0
            pack_num = 0
    else:
        print("  No backup found, starting fresh.")
        pack_state = init_pack_state()
        white_streak = int(get_stat(conn, "white_streak", "0"))
        total_pulls = int(get_stat(conn, "total_pulls", "0"))
        pack_num = int(get_stat(conn, "pack_num", "0"))

    # Graceful shutdown
    running = True
    def shutdown(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # Set terminal to raw mode for keypress detection
    old_term_settings = termios.tcgetattr(sys.stdin)
    tty.setcbreak(sys.stdin.fileno())

    # Set up fixed header + scrolling area
    setup_scroll_region()
    update_header(conn, white_streak, pack_state)
    print("  Pulling packs... (Ctrl+C to stop | r=raid)\n")

    while running:
        try:
            # Sync to get current balance
            pack_state = sync_pack_state(pack_state)
            balance = pack_state.get("balance", 0)
            update_header(conn, white_streak, pack_state)

            # Check for pending keypress before pull
            if select.select([sys.stdin], [], [], 0)[0]:
                key = sys.stdin.read(1)
                if key.lower() == "r":
                    run_raid(conn)
                    update_header(conn, white_streak, pack_state)
                    continue

            if balance <= 0:
                action = countdown(2, "Refreshing packs")
                if action == "r":
                    run_raid(conn)
                    update_header(conn, white_streak, pack_state)
                pack_state = init_pack_state()
                continue

            # Determine if gold pack
            is_gold = white_streak >= GOLD_PACK_THRESHOLD

            # Pull!
            try:
                cards, pack_state = pull_pack(pack_state, guaranteed_sr_plus=is_gold)
            except urllib.error.HTTPError as e:
                if "invalid pack state" in str(e.read().decode()).lower():
                    pack_state = init_pack_state()
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                print(f"\n  ⚠️  Pull failed: {e}")
                action = countdown(15, "Retrying after timeout")
                if action == "r":
                    run_raid(conn)
                    update_header(conn, white_streak, pack_state)
                continue

            pack_num += 1
            total_pulls += len(cards)

            # Save cards
            new_flags = []
            has_sr_plus = False
            for card in cards:
                is_new = save_card(conn, card)
                new_flags.append(is_new)
                if card.get("rarity_rank") in ("SR", "SSR", "UR", "LR"):
                    has_sr_plus = True

            # Update white streak
            if is_gold or has_sr_plus:
                white_streak = 0
            else:
                white_streak = min(GOLD_PACK_THRESHOLD, white_streak + 1)

            # Persist state
            set_stat(conn, "pack_state", json.dumps(pack_state))
            set_stat(conn, "white_streak", white_streak)
            set_stat(conn, "total_pulls", total_pulls)
            set_stat(conn, "pack_num", pack_num)
            conn.commit()

            # Check trophies
            new_trophies = check_trophies(conn, total_pulls, cards)
            conn.commit()

            # Display pack in scroll area
            if is_gold:
                print(f"\n  🌟 GOLD PACK! (Guaranteed SR+)")
            print_pack(cards, pack_num, total_pulls, new_flags, conn)

            # Show newly earned trophies
            for tid in new_trophies:
                desc = get_trophy_description(tid)
                print(f"  🏆 {BOLD}TROPHY UNLOCKED: {tid}{RESET} — {desc}")

            # Update fixed header
            update_header(conn, white_streak, pack_state)

            # Export every 100 pulls
            last_export = int(get_stat(conn, "last_export_at_pull", "0"))
            if total_pulls - last_export >= EXPORT_EVERY:
                try:
                    filepath, card_count = export_backup(conn, pack_state, white_streak, total_pulls)
                    set_stat(conn, "last_export_at_pull", total_pulls)
                    conn.commit()
                    print(f"\n  💾 Exported backup ({card_count} cards) → {os.path.basename(filepath)}")
                except Exception as e:
                    print(f"\n  ⚠️  Export failed: {e}")

            # Pace requests
            action = countdown(3, "Next pull")
            if action == "r":
                run_raid(conn)
                update_header(conn, white_streak, pack_state)

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"\n  ⚠️  Network error: {e}")
            action = countdown(30, "Retrying after error")
            if action == "r":
                run_raid(conn)
                update_header(conn, white_streak, pack_state)
        except Exception as e:
            print(f"\n  ❌ Error: {e}")
            action = countdown(10, "Retrying")
            if action == "r":
                run_raid(conn)
                update_header(conn, white_streak, pack_state)

    # Restore terminal before final output
    termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_term_settings)
    restore_terminal()

    # Final save + export
    set_stat(conn, "pack_state", json.dumps(pack_state))
    conn.commit()
    try:
        filepath, card_count = export_backup(conn, pack_state, white_streak, total_pulls)
        print(f"  💾 Final export ({card_count} cards) → {os.path.basename(filepath)}")
    except Exception as e:
        print(f"  ⚠️  Final export failed: {e}")
    conn.close()

    print(f"  Saved. {pack_num} packs pulled, {total_pulls} total cards.")
    print("  Run again to resume.")


if __name__ == "__main__":
    main()
