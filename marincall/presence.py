"""Opt-in activity detection. Never publish window titles or executable paths."""
import ctypes
import os
from pathlib import Path

GAMES = {
    "cs2": "Counter-Strike 2", "dota2": "Dota 2", "gta5": "GTA V", "gta5_enhanced": "GTA V",
    "valorant-win64-shipping": "Valorant", "fortniteclient-win64-shipping": "Fortnite",
    "r5apex": "Apex Legends", "robloxplayerbeta": "Roblox", "terraria": "Terraria",
    "eldenring": "Elden Ring", "league of legends": "League of Legends", "rustclient": "Rust",
    "tanks": "Мир танков", "worldoftanks": "World of Tanks", "tarkov": "Escape from Tarkov",
    "escapefromtarkov": "Escape from Tarkov", "factorio": "Factorio", "witcher3": "The Witcher 3",
    "overwatch": "Overwatch 2", "warframe.x64": "Warframe", "destiny2": "Destiny 2",
    "minecraft.windows": "Minecraft", "cyberpunk2077": "Cyberpunk 2077", "tslgame": "PUBG",
    "helldivers2": "Helldivers 2", "eurotrucks2": "Euro Truck Simulator 2", "geometrydash": "Geometry Dash",
}


def game_name(exe, custom=""):
    key = Path(exe).name.casefold().removesuffix(".exe")
    for item in custom.split(","):
        name = Path(item.strip()).name
        if key and name.casefold().removesuffix(".exe") == key:
            return name[:-4][:48] if name.lower().endswith(".exe") else name[:48]
    return GAMES.get(key, "")


def current_game(settings):
    if not settings.get("game_activity") or os.name != "nt":
        return ""
    from .appaudio import process
    try:
        user = ctypes.windll.user32
        pid = ctypes.c_uint()
        user.GetForegroundWindow.restype = ctypes.c_void_p
        user.GetWindowThreadProcessId(ctypes.c_void_p(user.GetForegroundWindow()), ctypes.byref(pid))
        info = process(pid.value) if pid.value else None
        return game_name(info["path"], settings.get("game_exes", "")) if info else ""
    except (OSError, ValueError):
        return ""
