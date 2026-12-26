"""Malformed ``album_ids`` must not discard entries from earlier successful rows."""

from __future__ import annotations

import json

import pytest

from cloudalbumsync.models import WritebackOperation
from cloudalbumsync.photos_jxa import _PartialJxaFailure, _process_jxa_results


def test_non_mapping_album_ids_keeps_prior_entries() -> None:
    batch = [WritebackOperation(uuid="A", op_hash="h1"), WritebackOperation(uuid="B", op_hash="h2")]
    stdout = json.dumps(
        [
            {"uuid": "A", "status": "ok", "album_ids": {}},
            {"uuid": "B", "status": "ok", "album_ids": "oops"},
        ]
    )
    with pytest.raises(_PartialJxaFailure) as info:
        _process_jxa_results(
            batch, stdout, applied_state={}, missing_state={}, watermark=0.0, now=0.0
        )
    assert [e.uuid for e in info.value.entries] == ["A"]
    assert "malformed album_ids" in info.value.errors[0]
