#!/usr/bin/env python3
"""Configure local Codex and Claude Code clients for PoolPilot."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib

INFERENCE = "https://openclaws-mac-mini.tailc90c8f.ts.net:8317"
CATALOG = "https://openclaws-mac-mini.tailc90c8f.ts.net:8319/codex/models"


def atomic_private(path, value):
    # Write through a symlink (for example into a dotfiles repo) instead of replacing the link.
    path = Path(os.path.realpath(path))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(value if isinstance(value, bytes) else value.encode())
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


def backup(path, keep=2):
    if path.exists():
        prefix = path.name + ".before-poolpilot-"
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dest = path.with_name(prefix + timestamp)
        suffix = 1
        while dest.exists():
            dest = path.with_name(f"{prefix}{timestamp}-{suffix}")
            suffix += 1
        atomic_private(dest, path.read_bytes())
        if keep >= 0:
            backups = sorted(
                entry for entry in path.parent.iterdir()
                if entry.name.startswith(prefix) and not entry.is_dir()
            )
            if backups:
                # Always preserve backups[0] (the original pre-PoolPilot config) plus the latest `keep` backups.
                kept = {backups[0], *backups[-keep:]} if keep else {backups[0]}
                for stale in backups:
                    if stale in kept:
                        continue
                    try:
                        stale.unlink()
                    except OSError:
                        pass


DISCOVERY_FEATURE = "api_key_model_discovery"
DISCOVERY_COMMENT = "  # PoolPilot: keep the remote model catalog when the desktop disables this rollout"


def pin_catalog_discovery(raw):
    """Pin the feature that lets a bearer-key provider load its remote model catalog.

    Codex counts `experimental_bearer_token` as API-key auth. Codex desktop then sends its
    statsig rollout for API-key model discovery as a runtime feature. When that rollout is off,
    the picker receives no models from a `model_catalog_url` provider. An explicit `[features]`
    entry in config.toml is protected from runtime overrides.
    """
    parsed = tomllib.loads(raw)
    features = parsed.get("features", {})
    if not isinstance(features, dict):
        raise ValueError("config.toml defines features in an unsupported form.")
    if features.get(DISCOVERY_FEATURE) is True:
        return raw
    line = f"{DISCOVERY_FEATURE} = true{DISCOVERY_COMMENT}"
    lines = raw.splitlines(keepends=True)
    header = re.compile(r"^\s*\[\s*features\s*\]\s*(#.*)?$")
    any_header = re.compile(r"^\s*\[")
    key = re.compile(r"^\s*" + DISCOVERY_FEATURE + r"\s*=")
    start = next((index for index, text in enumerate(lines) if header.match(text)), None)
    if start is not None:
        end = next((index for index in range(start + 1, len(lines)) if any_header.match(lines[index])), len(lines))
        existing = next((index for index in range(start + 1, end) if key.match(lines[index])), None)
        if existing is not None:
            lines[existing] = line + "\n"
        else:
            lines.insert(start + 1, line + "\n")
        updated = "".join(lines)
    elif "features" in parsed:
        # Root dotted keys such as `features.x = true` appear before the first table header.
        root_end = next((index for index, text in enumerate(lines) if any_header.match(text)), len(lines))
        dotted = re.compile(r"^\s*features\s*\.\s*" + DISCOVERY_FEATURE + r"\s*=")
        existing = next((index for index in range(root_end) if dotted.match(lines[index])), None)
        if existing is None and not any(re.match(r"^\s*features\s*\.", text) for text in lines[:root_end]):
            raise ValueError("config.toml defines features in an unsupported form.")
        if existing is not None:
            lines[existing] = "features." + line + "\n"
        else:
            lines.insert(root_end, "features." + line + "\n")
        updated = "".join(lines)
    else:
        updated = raw.rstrip() + ("\n\n" if raw.strip() else "") + "[features]\n" + line + "\n"
    result = tomllib.loads(updated)
    if result.get("features", {}).get(DISCOVERY_FEATURE) is not True:
        raise ValueError("Could not enable remote model catalog discovery in config.toml.")
    return updated


CHATGPT_LOGIN_AUTH = '''# Use this Mac's ChatGPT sign-in for the desktop's native speed controls and the built-in image_gen tool.
# The gateway key below authenticates every request; the ChatGPT token is never sent to the hub.
# Codex refreshes that sign-in, so a revoked one fails account reads (and T3 Code's probe) until `codex login`.
requires_openai_auth = true'''
GATEWAY_ONLY_AUTH = '''# Authenticate with the gateway key alone: Codex never reads or refreshes a ChatGPT sign-in here.
# Codex desktop then hides its speed picker and sends every request at Standard; the CLI still sends service_tier.
requires_openai_auth = false'''
MANAGED_PROVIDER_KEYS = {"name", "base_url", "model_catalog_url", "wire_api", "supports_websockets",
                         "requires_openai_auth", "experimental_bearer_token"}
DESKTOP_APPS = (Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli"), Path("/Applications/Codex.app"),
                Path.home() / "Applications/Codex.app")


def codex_desktop_installed(candidates=DESKTOP_APPS):
    return any(path.exists() for path in candidates)


def provider(client_key, catalog, inference=INFERENCE, chatgpt_login=True, extra=""):
    return f'''
[model_providers.poolpilot]
name = "PoolPilot"
base_url = "{inference}/v1"
model_catalog_url = "{catalog}"
wire_api = "responses"
supports_websockets = true
{CHATGPT_LOGIN_AUTH if chatgpt_login else GATEWAY_ONLY_AUTH}
experimental_bearer_token = {json.dumps(client_key)}
''' + extra


def installed_chatgpt_login(raw):
    """The ChatGPT sign-in choice an installed PoolPilot provider made, or None, so a reinstall keeps it."""
    if not raw:
        return None
    value = tomllib.loads(raw).get("model_providers", {}).get("poolpilot", {}).get("requires_openai_auth")
    return value if isinstance(value, bool) else None


def select_default_provider(raw):
    """Set the top-level `model_provider` without touching profiles or multi-line strings."""
    expected = {**tomllib.loads(raw), "model_provider": "poolpilot"}
    line = 'model_provider = "poolpilot"\n'
    lines = raw.splitlines(keepends=True)
    for index, text in enumerate(lines):
        if re.match(r"^\s*model_provider\s*=", text):
            candidate = "".join(lines[:index] + [line] + lines[index + 1:])
            try:
                if tomllib.loads(candidate) == expected:
                    return candidate
            except tomllib.TOMLDecodeError:
                pass
    candidate = line + raw
    if tomllib.loads(candidate) != expected:
        raise ValueError("Could not select PoolPilot as the default Codex provider.")
    return candidate


def remove_managed_block(raw, begin, end):
    """Drop the managed provider, keeping any tables Codex appended inside the markers.

    Codex appends new tables (for example `[hooks.state]` trust entries) at the end of
    config.toml, which is inside the managed block. Deleting them would untrust hooks.
    """
    match = re.search(re.escape(begin) + r"\n?([\s\S]*?)" + re.escape(end) + r"\n?", raw)
    if match is None:
        return raw
    lines = match.group(1).splitlines(keepends=True)
    header = re.compile(r"^\s*\[")
    ours = re.compile(r"^\s*\[\s*model_providers\s*\.\s*poolpilot\s*\]")
    foreign = next((index for index, text in enumerate(lines) if header.match(text) and not ours.match(text)), len(lines))
    kept = "".join(lines[foreign:]).strip()
    before, after = raw[:match.start()], raw[match.end():]
    return before.rstrip() + ("\n\n" + kept + "\n" if kept else "\n") + (("\n" + after) if after.strip() else "")


def reads_as(text, expected):
    try:
        return tomllib.loads(text) == expected
    except tomllib.TOMLDecodeError:
        return False


def provider_extras(raw, begin, end):
    """Settings added to the PoolPilot provider that the installer doesn't manage, such as `stream_max_retries`.

    Returns the config without the lines after the END marker that still belong to the provider table
    (left there, they would land in whatever table precedes the rewritten block), and the text to carry
    into the new block: lines after the managed keys and after END verbatim, then any other unmanaged keys.
    """
    match = re.search(re.escape(begin) + r"\n?([\s\S]*?)" + re.escape(end) + r"\n?", raw)
    if match is None:
        return raw, ""
    header = re.compile(r"^\s*\[")

    def until_header(lines):
        stop = next((index for index, text in enumerate(lines) if header.match(text)), len(lines))
        return "".join(lines[:stop]).strip("\n"), stop

    block = match.group(1).splitlines(keepends=True)
    token = next((index for index, text in enumerate(block)
                  if re.match(r"^\s*experimental_bearer_token\s*=", text)), None)
    kept, _ = until_header(block[token + 1:]) if token is not None else ("", 0)
    tail = raw[match.end():].splitlines(keepends=True)
    moved, stop = until_header(tail)
    verbatim = "\n".join(filter(None, [kept, moved]))
    listed = set(tomllib.loads(verbatim)) if verbatim else set()
    provider_table = tomllib.loads(raw).get("model_providers", {}).get("poolpilot", {})
    loose = []
    for key, value in provider_table.items():
        if key in MANAGED_PROVIDER_KEYS or key in listed:
            continue
        if isinstance(value, (str, int, float, bool)):
            loose.append(f"{key} = {json.dumps(value)}")
        else:
            # A table or list moves only as the owner's own line, when that line says all of it. codex_config refuses
            # the rest.
            loose += [text.strip() for text in block[:token] if reads_as(text, {key: value})]
    extra = "\n".join(filter(None, [verbatim, *loose]))
    return raw[:match.end()] + "".join(tail[stop:]), (extra + "\n" if extra else "")


def codex_config(raw, client_key, catalog, inference=INFERENCE, chatgpt_login=None):
    begin = "# BEGIN POOLPILOT MANAGED PROVIDER"
    end = "# END POOLPILOT MANAGED PROVIDER"
    original = tomllib.loads(raw)
    if original.get("model_catalog_json"):
        raise ValueError("A local Codex catalog is configured and overrides remote discovery.")
    if chatgpt_login is None:
        installed = installed_chatgpt_login(raw) if begin in raw else None
        chatgpt_login = True if installed is None else installed
    extra = ""
    if begin in raw:
        raw, extra = provider_extras(raw, begin, end)
        raw = remove_managed_block(raw, begin, end)
    elif "poolpilot" in original.get("model_providers", {}):
        raise ValueError("A different PoolPilot provider already exists.")
    raw = select_default_provider(raw)
    raw = pin_catalog_discovery(raw)
    block = provider(client_key, catalog, inference, chatgpt_login, extra).lstrip()
    updated = raw.rstrip() + "\n\n" + begin + "\n" + block + end + "\n"
    added = {key: value for key, value in original.get("model_providers", {}).get("poolpilot", {}).items()
             if key not in MANAGED_PROVIDER_KEYS}
    kept = tomllib.loads(updated)["model_providers"]["poolpilot"]
    lost = [key for key, value in added.items() if kept.get(key) != value]
    if lost:
        raise ValueError(f"Can't carry {', '.join(lost)} under [model_providers.poolpilot] in config.toml over to the new "
                         f"provider block. Write each on one line right after '{end}', then run the installer again. "
                         "Nothing was changed.")
    return updated


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("key_file", type=Path)
    parser.add_argument("--defaults", action="store_true", help="Select PoolPilot for normal Codex and Claude Code launches.")
    parser.add_argument("--catalog", default=CATALOG)
    parser.add_argument('--inference', default=INFERENCE)
    parser.add_argument("--chatgpt-login", choices=("use", "skip"),
                        help="use: rely on this Mac's ChatGPT sign-in (desktop speed picker, image_gen). "
                             "skip: the gateway key alone, never needing `codex login`; Codex desktop then "
                             "sends every request at Standard. "
                             "Default: keep the installed choice, or use on a first install.")
    parser.add_argument("--allow-desktop-standard", action="store_true",
                        help="Allow --chatgpt-login skip on a Mac with the Codex desktop app, "
                             "which then loses Fast and Ultrafast.")
    args = parser.parse_args()
    key = args.key_file.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,256}", key):
        raise ValueError("Invalid Mini client key file.")
    home = Path.home()
    support = home / "Library/Application Support/PoolPilot"
    local_key = support / "mini-client-key"
    codex = home / ".codex"
    global_config = codex / "config.toml"
    profile = codex / "poolpilot.config.toml"
    claude_config = home / ".claude" / "settings.json"
    global_raw = global_config.read_text() if global_config.exists() else ""
    if args.chatgpt_login:
        chatgpt_login = args.chatgpt_login == "use"
        if not chatgpt_login and codex_desktop_installed() and not args.allow_desktop_standard:
            parser.error("--chatgpt-login skip makes the Codex desktop app on this Mac hide its speed picker and "
                         "send every request at Standard, so Fast and Ultrafast stop working there. Keep the "
                         "ChatGPT sign-in (omit the flag or pass `use`), or add --allow-desktop-standard.")
    else:
        installed = [installed_chatgpt_login(path.read_text()) for path in (global_config, profile) if path.exists()]
        chatgpt_login = next((value for value in installed if value is not None), True)
    profile_text = pin_catalog_discovery('model_provider = "poolpilot"\n'
                                         + provider(key, args.catalog, args.inference, chatgpt_login))
    updated_codex = updated_claude = None
    if args.defaults:
        updated_codex = codex_config(global_raw, key, args.catalog, args.inference, chatgpt_login)
        settings = json.loads(claude_config.read_text()) if claude_config.exists() else {}
        env = settings.setdefault("env", {})
        header = env.get("ANTHROPIC_CUSTOM_HEADERS", "")
        lines = [line for line in header.splitlines() if not line.casefold().startswith("x-poolpilot-catalog:")]
        env.update({
            "ANTHROPIC_BASE_URL": args.inference,
            "ANTHROPIC_AUTH_TOKEN": key,
            "ANTHROPIC_CUSTOM_HEADERS": "\n".join([*lines, "X-PoolPilot-Catalog: claude"]),
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        })
        updated_claude = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    backup(profile)
    atomic_private(local_key, key + "\n")
    atomic_private(profile, profile_text)
    if args.defaults:
        backup(global_config)
        backup(claude_config)
        atomic_private(global_config, updated_codex)
        atomic_private(claude_config, updated_claude)
    print("PoolPilot Codex profile installed" + (" and Codex and Claude Code defaults updated." if args.defaults else "."))
    if not chatgpt_login and codex_desktop_installed():
        print("Warning: Codex uses the gateway key alone here, so the Codex desktop app sends every request at "
              "Standard. Rerun with --chatgpt-login use to get Fast and Ultrafast back in the desktop.")


if __name__ == "__main__":
    main()
