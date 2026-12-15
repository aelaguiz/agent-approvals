"""Publish the journeys of related approval cards together on the hub."""
import hashlib
import json
import logging
import os
import secrets
import subprocess
import tempfile
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urljoin, urlsplit

from . import cards, config, core, digest, journey, slackapi, store

log = logging.getLogger("approvals")
SETTLED_DAYS = 7
SETTLED_LIMIT = 20
PAGE_TITLE = "Related approvals"


def _waiting_since(rec):
    if wait := cards.on_you(rec):
        return store.parse(wait["at"])
    return digest.waiting_since(rec)


def _page_card(rec):
    version = rec["versions"][-1]
    url = version["journey_url"]
    data = version["journey_data"]
    # These fields are already in the published individual journey of this version.
    return {
        "id": rec["id"], "title": version["card"]["title"], "journey_url": url,
        "image_base": urljoin(url, "."), "entries": data["entries"], "images": data["images"],
    }


def build_pages(records, now):
    """Collect eligible journeys and their Slack group label by channel, test flag and name."""
    cutoff = now - timedelta(days=SETTLED_DAYS)
    targets = config.targets()
    origins = config.settings().get("group_journey_origins")
    buckets = defaultdict(list)
    for rec in records:
        if not rec.get("thread_ts") or rec["status"] == "withdrawn":
            continue
        target = targets.get(rec.get("target"))
        if not target:
            continue
        name = cards.part_of(rec, rec["versions"][-1]["card"])
        if key := cards.name_key(name):
            buckets[target["channel"], bool(rec.get("test")), key].append((rec, " ".join(name.split())))

    pages = {}
    for key, records_with_names in buckets.items():
        waiting, settled = [], []
        for rec, name in records_with_names:
            version = rec["versions"][-1]
            open_ = digest.waiting(rec)
            try:
                url = urlsplit(version.get("journey_url") or "")
            except ValueError:
                continue
            if url.scheme != "https" or not url.hostname or url.username is not None:
                continue
            if origins and f"{url.scheme}://{url.netloc}" not in origins:
                continue
            if not version.get("journey_data"):
                continue   # there are no picture references on older published versions
            if open_:
                waiting.append((_waiting_since(rec), rec["id"], rec, name))
            elif rec["status"] in core.FINAL and (at := (rec.get("decision") or {}).get("at")):
                if (decided := store.parse(at)) >= cutoff:
                    settled.append((decided, rec["id"], rec, name))

        shown = sorted(waiting, reverse=True) + sorted(settled, reverse=True)[:SETTLED_LIMIT]
        if not shown:
            continue
        name = max(shown, key=lambda item: (item[2]["created"], item[1]))[3]
        pages[key] = (name, [_page_card(rec) for _, _, rec, _ in shown])
    return pages


def _save_state(path, state):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-groups-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)


def refresh(records):
    """Publish only changed pages and return the IDs whose buttons need to be redrawn."""
    pages = {json.dumps(key, ensure_ascii=False): page for key, page in build_pages(records, store.now()).items()}
    path = config.HOME / "groups.json"
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    current = {r["id"]: r["group"] for r in records if r.get("group")}
    wanted = {}
    for state_key in dict.fromkeys([*pages, *state]):
        name, shown = pages.get(state_key, ("", []))
        previous = state.get(state_key)
        if previous is None and len(shown) < 2:
            continue
        # Past readers can still open the address after the Slack buttons disappear.
        page = {"name": PAGE_TITLE, "cards": shown}
        fingerprint = hashlib.sha256(json.dumps(page, sort_keys=True).encode()).hexdigest()
        try:
            if previous is None:
                previous = state[state_key] = {"slug": secrets.token_hex(16)}
            if previous.get("fingerprint") != fingerprint:
                # The publisher can overwrite the page and then fail its purge or readback.
                previous.pop("fingerprint", None)
                _save_state(path, state)
                with tempfile.TemporaryDirectory(prefix="approvals-group-") as folder:
                    journey.write_html(folder, page)
                    url = slackapi.share_page(folder, PAGE_TITLE, "Journeys from related approval cards.", slug=previous["slug"])
                if not url:
                    raise RuntimeError("page_share_command is unset")
                state[state_key] = {**previous, "url": url, "fingerprint": fingerprint}
                _save_state(path, state)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            state[state_key] = previous
            log.warning("group page for %s failed, will retry: %s", name or previous["slug"], e)
            # The previous page may include a journey that no longer belongs here.
            continue
        if len(shown) >= 2:
            group = {"url": state[state_key]["url"], "count": len(shown), "name": name}
            wanted.update((card["id"], group) for card in shown)

    changed = []
    for rid in sorted(current.keys() | wanted.keys()):
        group = wanted.get(rid)
        if group == current.get(rid):
            continue

        def set_group(rec):
            if group:
                rec["group"] = group
            else:
                rec.pop("group", None)
            rec["card_dirty"] = True

        try:
            store.update(rid, set_group)
        except FileNotFoundError:
            continue   # a test card was purged during the publish
        changed.append(rid)
    return changed
