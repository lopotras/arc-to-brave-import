#!/usr/bin/env python3
"""Migrate Arc profiles, spaces/pinned tabs/bookmarks and Web Store extensions to Brave (macOS).

Usage: python3 arc_to_brave.py [--dry-run] [--auto-extensions] [--no-open-store]
Quit Arc and Brave first. Launch Brave once before running (so its Local State exists).
"""
import argparse, copy, hashlib, json, shutil, subprocess, sys, time, uuid
from pathlib import Path

HOME = Path.home()
ARC_ROOT = HOME / "Library/Application Support/Arc"
ARC_DATA = ARC_ROOT / "User Data"
BRAVE_ROOT = HOME / "Library/Application Support/BraveSoftware"
# First channel (stable, beta, nightly) whose Local State exists; default stable.
BRAVE_DATA, BRAVE_BIN = next(
    ((BRAVE_ROOT / d, f"/Applications/{a}.app/Contents/MacOS/{a}")
     for d, a in (("Brave-Browser", "Brave Browser"), ("Brave-Browser-Beta", "Brave Browser Beta"),
                  ("Brave-Browser-Nightly", "Brave Browser Nightly"))
     if (BRAVE_ROOT / d / "Local State").exists()),
    (BRAVE_ROOT / "Brave-Browser", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"))
WEBSTORE_UPDATE = "https://clients2.google.com/service/update2/crx"
IMPORT_FOLDER = "Arc import"
STAMP = time.strftime("%Y%m%d-%H%M%S")


# ---------- generic helpers ----------

def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data, dry):
    if dry:
        return print(f"  [dry-run] would write {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(f"{path.name}.arc-backup-{STAMP}"))
    path.write_text(json.dumps(data, indent=3, ensure_ascii=False), encoding="utf-8")


def pairs(seq):
    """Arc stores maps as flat lists: [key, value, key, value, ...]."""
    return zip(seq[0::2], seq[1::2])


def profile_dir(spec):
    """Arc profile spec -> Chromium profile dir ('Default', 'Profile 1', ...)."""
    if isinstance(spec, dict):
        if "directoryBasename" in spec:
            return spec["directoryBasename"]
        for v in spec.values():
            found = profile_dir(v)
            if found != "Default":
                return found
    return "Default"


def running(app):
    return subprocess.run(["pgrep", "-x", app], capture_output=True).returncode == 0


# ---------- Arc: read sidebar (spaces, pinned tabs, favorites) ----------

def sidebar_container():
    data = load_json(ARC_ROOT / "StorableSidebar.json")
    if not data:
        sys.exit(f"Cannot read {ARC_ROOT / 'StorableSidebar.json'}")
    containers = data["sidebar"]["containers"]
    return next(c for c in containers if isinstance(c, dict) and "spaces" in c and "items" in c)


def item_tree(item_id, items):
    """Arc item -> generic node {'title', 'url'} or {'title', 'children'}."""
    item = items.get(item_id)
    if not item:
        return []
    tab = item.get("data", {}).get("tab")
    if tab:
        return [{"title": item.get("title") or tab.get("savedTitle") or tab.get("savedURL", ""),
                 "url": tab.get("savedURL", "")}]
    children = [n for cid in item.get("childrenIds", []) for n in item_tree(cid, items)]
    if item.get("title"):
        return [{"title": item["title"], "children": children}]
    return children  # untitled split views / groups: flatten into parent


def arc_sidebar_by_profile():
    """{profile_dir: [folder nodes]} built from spaces, pinned/unpinned tabs and favorites."""
    c = sidebar_container()
    items = {i["id"]: i for i in c["items"] if isinstance(i, dict)}
    result = {}
    for spec, fav_id in pairs(c.get("topAppsContainerIDs", [])):
        favs = [n for cid in items.get(fav_id, {}).get("childrenIds", []) for n in item_tree(cid, items)]
        if favs:
            result.setdefault(profile_dir(spec), []).append({"title": "Favorites", "children": favs})
    for n, space in enumerate((s for s in c["spaces"] if isinstance(s, dict)), 1):
        ids = dict((k if isinstance(k, str) else next(iter(k)), v)
                   for k, v in pairs(space.get("newContainerIDs") or space.get("containerIDs", [])))
        kids = lambda key: [x for cid in items.get(ids.get(key), {}).get("childrenIds", [])
                            for x in item_tree(cid, items)]
        pinned, unpinned = kids("pinned"), kids("unpinned")
        if unpinned:
            pinned.append({"title": "Unpinned tabs", "children": unpinned})
        result.setdefault(profile_dir(space.get("profile")), []).append(
            {"title": space.get("title") or f"Space {n}", "children": pinned})
    return result


def dig(obj, *keys):
    for k in keys:
        obj = obj.get(k) if isinstance(obj, dict) else None
    return obj


def space_rgb(space):
    """(r, g, b) 0-255 of an Arc space theme. Paths from arc-to-zen's workspace_themes.py."""
    theme = dig(space, "customInfo", "windowTheme") or {}
    style = dig(theme, "background", "single", "_0", "style", "color", "_0") or {}
    for c in (dig(theme, "primaryColorPalette", "midTone"),
              dig(style, "blendedSingleColor", "_0", "color"),
              (dig(style, "blendedGradient", "_0", "baseColors") or [None])[0]):
        if isinstance(c, dict) and all(k in c for k in ("red", "green", "blue")):
            return tuple(round(max(0.0, min(1.0, float(c[k]))) * 255) for k in ("red", "green", "blue"))
    return None


def arc_colors_by_profile():
    """{profile_dir: (r, g, b)} = theme color of the first space in each Arc profile."""
    colors = {}
    for space in (s for s in sidebar_container()["spaces"] if isinstance(s, dict)):
        rgb = space_rgb(space)
        if rgb:
            colors.setdefault(profile_dir(space.get("profile")), rgb)
    return colors


# ---------- Arc: profiles, Chromium bookmarks, extensions ----------

def arc_profiles():
    cache = load_json(ARC_DATA / "Local State", {}).get("profile", {}).get("info_cache", {})
    # Skip Arc-internal profiles such as "__ARC_SYSTEM_PROFILE".
    return {d: v.get("name", d) for d, v in cache.items()
            if not v.get("name", "").startswith("__")} or {"Default": "Default"}


def chromium_to_generic(node):
    if node.get("type") == "url":
        return {"title": node.get("name", ""), "url": node.get("url", "")}
    return {"title": node.get("name", ""), "children": [chromium_to_generic(c) for c in node.get("children", [])]}


def arc_bookmarks(pdir):
    roots = load_json(ARC_DATA / pdir / "Bookmarks", {}).get("roots", {})
    kids = [chromium_to_generic(c) for r in roots.values() if isinstance(r, dict) for c in r.get("children", [])]
    return [{"title": "Arc bookmarks", "children": kids}] if kids else []


def extension_name(ext_dir, manifest):
    name = manifest.get("name", ext_dir.parent.name)
    if name.startswith("__MSG_"):
        key = name[6:-2]
        msgs = load_json(ext_dir / "_locales" / manifest.get("default_locale", "en") / "messages.json", {})
        name = next((v["message"] for k, v in msgs.items() if k.lower() == key.lower()), name)
    return name


def arc_extensions(pdir):
    """[(id, name)] for enabled Chrome Web Store extensions of one Arc profile."""
    prefs = {}
    for f in ("Preferences", "Secure Preferences"):
        prefs.update(load_json(ARC_DATA / pdir / f, {}).get("extensions", {}).get("settings", {}))
    out = []
    for ext in sorted((ARC_DATA / pdir / "Extensions").glob("*")):
        versions = sorted(ext.glob("*/manifest.json"))
        manifest = load_json(versions[-1], {}) if versions else {}
        if WEBSTORE_UPDATE not in manifest.get("update_url", ""):
            continue  # skip Arc built-ins and sideloaded extensions
        if prefs.get(ext.name, {}).get("disable_reasons"):
            continue  # disabled in Arc
        out.append((ext.name, extension_name(versions[-1].parent, manifest)))
    return out


# ---------- Brave: profiles and Chromium Bookmarks file ----------

def chrome_time():
    return str(int((time.time() + 11644473600) * 1_000_000))  # microseconds since 1601


def to_chromium(node, next_id):
    base = {"date_added": chrome_time(), "guid": str(uuid.uuid4()), "id": str(next(next_id)), "name": node["title"]}
    if "url" in node:
        return {**base, "type": "url", "url": node["url"]}
    return {**base, "type": "folder", "date_modified": chrome_time(),
            "children": [to_chromium(c, next_id) for c in node["children"]]}


def checksum(roots):
    """Chromium BookmarkCodec checksum: MD5 over id, UTF-16 title, type (+url), pre-order."""
    md5 = hashlib.md5()
    def walk(n):
        md5.update(n["id"].encode()); md5.update(n["name"].encode("utf-16-le"))
        if n["type"] == "url":
            md5.update(b"url"); md5.update(n["url"].encode())
        else:
            md5.update(b"folder"); [walk(c) for c in n.get("children", [])]
    for key in ("bookmark_bar", "other", "synced"):
        if key in roots:
            walk(roots[key])
    return md5.hexdigest()


def empty_bookmarks():
    root = lambda i, name: {"children": [], "date_added": chrome_time(), "date_modified": "0",
                            "guid": str(uuid.uuid4()), "id": str(i), "name": name, "type": "folder"}
    return {"roots": {"bookmark_bar": root(1, "Bookmarks bar"), "other": root(2, "Other bookmarks"),
                      "synced": root(3, "Mobile bookmarks")}, "version": 1}


def write_brave_bookmarks(pdir, folders, dry):
    path = BRAVE_DATA / pdir / "Bookmarks"
    data = load_json(path) or empty_bookmarks()
    bar = data["roots"]["bookmark_bar"]
    bar["children"] = [c for c in bar["children"] if c.get("name") != IMPORT_FOLDER]  # idempotent re-run
    ids = []
    def collect(n):
        ids.append(int(n.get("id", 0))); [collect(c) for c in n.get("children", [])]
    [collect(r) for r in data["roots"].values() if isinstance(r, dict)]
    counter = iter(range(max(ids, default=3) + 1, 10**12))
    bar["children"].append(to_chromium({"title": IMPORT_FOLDER, "children": folders}, counter))
    data["checksum"] = checksum(data["roots"])
    save_json(path, data, dry)


def brave_profile_for(arc_dir, arc_name, local_state, dry):
    """Arc 'Default' -> Brave 'Default'; others -> new Brave profile named like the Arc one (reused on re-run)."""
    cache = local_state.setdefault("profile", {}).setdefault("info_cache", {})
    if arc_dir == "Default":
        return "Default"
    existing = next((d for d, v in cache.items() if v.get("name") == arc_name), None)
    if existing:
        return existing
    n = 1
    while f"Profile {n}" in cache or (BRAVE_DATA / f"Profile {n}").exists():
        n += 1
    pdir = f"Profile {n}"
    cache[pdir] = {"name": arc_name, "is_using_default_name": False,
                   "avatar_icon": "chrome://theme/IDR_PROFILE_AVATAR_26"}
    update_prefs(pdir, lambda p: p.setdefault("profile", {}).update(name=arc_name), dry)
    return pdir


def update_prefs(pdir, change, dry):
    path = BRAVE_DATA / pdir / "Preferences"
    prefs = load_json(path, {})
    change(prefs)
    save_json(path, prefs, dry)


def set_profile_color(pdir, rgb, dry):
    """Same prefs as Chromium ThemeService::SetUserColorAndBrowserColorVariant (theme_service.cc)."""
    argb = ((0xFF << 24) | (rgb[0] << 16) | (rgb[1] << 8) | rgb[2]) - (1 << 32)  # signed SkColor
    def change(p):
        p.setdefault("extensions", {}).setdefault("theme", {}).update(id="user_color_theme_id")
        p["extensions"]["theme"].pop("pack", None)
        theme = p.setdefault("browser", {}).setdefault("theme", {})
        theme.update({"user_color2": argb, "color_variant2": 1})  # 1 = kTonalSpot
        theme.pop("is_grayscale2", None)
        p.get("autogenerated", {}).get("theme", {}).pop("color", None)
    update_prefs(pdir, change, dry)
    # Never write Local State picker colors: Chromium aborts on startup if profile_highlight_color exists
    # without default_avatar_fill/stroke_color (profile_attributes_entry.cc GetProfileThemeColorsIfSet).


def repair_picker_colors(local_state):
    """Remove a lone profile_highlight_color written by older versions of this script (it crashes Brave)."""
    for pdir, entry in local_state.get("profile", {}).get("info_cache", {}).items():
        if "profile_highlight_color" in entry and not (
                "default_avatar_fill_color" in entry and "default_avatar_stroke_color" in entry):
            entry.pop("profile_highlight_color")
            print(f"Repaired {pdir}: removed profile_highlight_color (it made Brave crash on startup)")


def install_extensions(plan, auto, open_store, dry):
    if auto:  # Chromium "External Extensions": installs in EVERY Brave profile, Brave asks to enable each
        for ext_id in {e for exts in plan.values() for e, _ in exts}:
            save_json(BRAVE_DATA / "External Extensions" / f"{ext_id}.json",
                      {"external_update_url": WEBSTORE_UPDATE}, dry)
        return
    if not open_store or dry:
        return
    for pdir, exts in plan.items():  # per-profile: open Web Store pages, user clicks "Add to Brave"
        urls = [f"https://chromewebstore.google.com/detail/{e}" for e, _ in exts]
        if urls:
            subprocess.Popen([BRAVE_BIN, f"--profile-directory={pdir}", *urls])
            time.sleep(3)


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show the plan, write nothing")
    ap.add_argument("--auto-extensions", action="store_true",
                    help="auto-install the union of all extensions into all Brave profiles (External Extensions)")
    ap.add_argument("--no-open-store", action="store_true", help="do not open Web Store pages at the end")
    ap.add_argument("--no-colors", action="store_true", help="do not copy Arc space colors to Brave profiles")
    args = ap.parse_args()

    for app in ("Arc", "Brave Browser"):
        if running(app) and not args.dry_run:
            sys.exit(f"Quit {app} first (Cmd+Q).")
    local_state_path = BRAVE_DATA / "Local State"
    if not local_state_path.exists():
        found = sorted(str(p) for p in BRAVE_ROOT.glob("*/Local State")) if BRAVE_ROOT.exists() else []
        sys.exit(f"Not found: {local_state_path}\nHOME={HOME}\nBrave Local State files found: {found or 'none'}\n"
                 "Open Brave once, quit it, then re-run (do not use sudo).")
    try:
        local_state = json.loads(local_state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        sys.exit(f"Cannot read {local_state_path}: {e}")
    repair_picker_colors(local_state)

    sidebar = arc_sidebar_by_profile()
    colors = arc_colors_by_profile()
    ext_plan = {}
    for arc_dir, arc_name in arc_profiles().items():
        brave_dir = brave_profile_for(arc_dir, arc_name, local_state, args.dry_run)
        folders = sidebar.get(arc_dir, []) + arc_bookmarks(arc_dir)
        exts = arc_extensions(arc_dir)
        ext_plan[brave_dir] = exts
        rgb = colors.get(arc_dir)
        print(f"\nArc '{arc_name}' ({arc_dir}) -> Brave {brave_dir}")
        print(f"  bookmark folders: {', '.join(f['title'] for f in folders) or '-'}")
        print(f"  extensions: {', '.join(n for _, n in exts) or '-'}")
        print(f"  color: {'#%02x%02x%02x' % rgb if rgb else '-'}")
        write_brave_bookmarks(brave_dir, folders, args.dry_run)
        if rgb and not args.no_colors:
            set_profile_color(brave_dir, rgb, args.dry_run)

    save_json(local_state_path, local_state, args.dry_run)
    install_extensions(ext_plan, args.auto_extensions, not args.no_open_store, args.dry_run)
    print("\nDone. Backups: *.arc-backup-" + STAMP + " next to each changed file.")


if __name__ == "__main__":
    main()
