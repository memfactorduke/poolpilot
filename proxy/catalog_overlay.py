"""Build the proxy's model catalogs from its upstream catalogs plus OpenAI's live Codex catalog.

CLIProxyAPI routes and lists only models its catalogs define. Those catalogs come from
router-for-me/models and can trail an OpenAI release by days. This script writes both files the
proxy reads, with every model the live catalog lists added or refreshed:

    python3 proxy/catalog_overlay.py --live live.json --out DIR

`live.json` is one Codex account's `GET https://chatgpt.com/backend-api/codex/models` response.
Use an account without Ultrafast; the hub adds Ultrafast per account itself. Point the proxy at
the results with `models.catalog` and `models.codex-catalog` in its configuration.
"""
import argparse
import copy
import json
import re
import time
from pathlib import Path
from urllib.request import urlopen

UPSTREAM = 'https://raw.githubusercontent.com/router-for-me/models/refs/heads/main/'
# Plan sections whose accounts get the paid chat models; the free section has its own short list.
PAID_SECTIONS = ['codex-team', 'codex-plus', 'codex-pro']


def family(slug):
    """'gpt-6.2-sol' -> 'sol'; models of one family share routing metadata."""
    match = re.fullmatch(r'gpt-\d+(?:\.\d+)?-([a-z]+)', slug)
    return match.group(1) if match else None


def display_name(slug):
    """'gpt-6.2-sol' -> 'GPT 6.2 Sol', the proxy catalog's naming."""
    version, name = re.fullmatch(r'gpt-(\d+(?:\.\d+)?)-([a-z]+)', slug).groups()
    return f"GPT {version if '.' in version else version + '.0'} {name.title()}"


def merge_client_models(upstream, live):
    """OpenAI's live entries win; upstream-only entries (older or baseline models) stay."""
    fresh = []
    for model in live['models']:
        model = copy.deepcopy(model)
        model['service_tiers'] = [tier for tier in model.get('service_tiers') or [] if tier.get('id') != 'ultrafast']
        fresh.append(model)
    known = {model['slug'] for model in fresh}
    return {'models': fresh + [model for model in upstream['models'] if model['slug'] not in known]}


def merge_models(upstream, live, now=None):
    """Add each listed live chat model missing from a paid section, cloned from its family's newest entry."""
    merged = copy.deepcopy(upstream)
    added = []
    for section in PAID_SECTIONS:
        entries = merged[section]
        present = {entry['id'] for entry in entries}
        position = 0
        for model in live['models']:
            slug = model['slug']
            if slug in present or model.get('visibility') != 'list' or not family(slug):
                continue
            peers = [entry for entry in entries if family(entry['id']) == family(slug)]
            if not peers:
                continue
            entry = copy.deepcopy(max(peers, key=lambda peer: peer.get('created', 0)))
            entry.update(id=slug, display_name=display_name(slug), description=model['description'],
                         created=int(now or time.time()), context_length=model['context_window'])
            # New models lead the section, in the live catalog's order, as the newest ones.
            entries.insert(position, entry)
            position += 1
            present.add(slug)
            added.append((section, slug))
    return merged, added


def fetch(name):
    with urlopen(UPSTREAM + name, timeout=30) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--live', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    live = json.loads(args.live.read_text())
    models, added = merge_models(fetch('models.json'), live)
    client = merge_client_models(fetch('codex_client_models.json'), live)
    args.out.mkdir(parents=True, exist_ok=True)
    for name, data in [('models.json', models), ('codex_client_models.json', client)]:
        temporary = args.out / f'.{name}.tmp'
        temporary.write_text(json.dumps(data, indent=2) + '\n')
        temporary.replace(args.out / name)
    for section, slug in added:
        print(f'added {slug} to {section}')
    print(f"codex client catalog: {', '.join(model['slug'] for model in client['models'])}")


if __name__ == '__main__':
    main()
