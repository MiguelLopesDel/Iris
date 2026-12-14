#!/usr/bin/env python3
"""Create the synthetic two-account instance used by the recovery rehearsals.

``scripts/test_upgrade_recovery.sh`` runs it inside the image of the old version and
``tests/test_disposable_recovery.py`` runs it against the working tree. Sharing it
keeps the Docker rehearsal, which CI does not run, from falling behind the schema.

Writes ``data/`` under the current directory, which must not hold one with accounts,
and prints one JSON object describing what it made.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from core.accounts.auth import hash_password
from core.accounts.users_db import create_user, has_users
from core.catalog import media_vectors
from core.catalog.indexer_db import init_db
from core.catalog.space_catalog import add_item, space_root
from core.features.shared_spaces import add_member, create_space

PASSWORD = "synthetic recovery password"
SPACE_NAME = "Recovery family"


def seed_instance(data: Path) -> dict[str, object]:
    """Two accounts with one photo each, and a space where alice shared hers with bob."""
    users_db = data / "users.db"
    if has_users(users_db):
        raise SystemExit(f"{users_db} already has accounts; refusing to seed over them.")
    password_hash = hash_password(PASSWORD)
    users = {}
    hashes = {}
    for username, color in (("alice", (220, 40, 40)), ("bob", (40, 40, 220))):
        user = create_user(
            users_db,
            data,
            username=username,
            display_name=username.title(),
            password_hash=password_hash,
            is_admin=username == "alice",
        )
        image = user.media_root / f"{username}.jpg"
        Image.new("RGB", (32, 32), color).save(image)
        hashes[username] = hashlib.sha256(image.read_bytes()).hexdigest()
        init_db(user.db_path).close()
        with sqlite3.connect(user.db_path) as connection:
            cursor = connection.execute(
                "INSERT INTO media (arquivo, caminho) VALUES (?, ?)", (image.name, str(image))
            )
            media_vectors.store(connection, int(cursor.lastrowid), {"embedding": b"\0" * 16})
        users[username] = user

    alice = users["alice"]
    space = create_space(users_db, alice.id, SPACE_NAME)
    add_member(users_db, space.id, alice.id, "bob", "viewer")
    # The shared item is alice's photo, copied into the space's own store.
    item, _ = add_item(
        space_root(data, space.id), alice.media_root / "alice.jpg", "alice.jpg", alice.id
    )
    return {
        "space_id": space.id,
        "item_id": item.id,
        "alice_sha256": hashes["alice"],
        "bob_sha256": hashes["bob"],
    }


if __name__ == "__main__":
    print(json.dumps(seed_instance(Path("data"))))
