"""Which cards the Discord persona may offer a friend: module cards unless marked private."""
from __future__ import annotations

from connor import cards
from connor.modules import discover


def module_kinds() -> dict[str, cards.CardKind]:
    return {c.kind: c for m in discover().values() for c in m.cards}


def test_private_module_cards_are_marked():
    kinds = module_kinds()
    for kind in ("coding_task", "discord_draft", "discord_autoreply", "live_translation"):
        assert kinds[kind].shareable is False, kind


def test_a_new_module_card_is_shareable_unless_it_says_otherwise():
    off = cards.register(cards.CardKind("garden_report", "garden"))
    private = cards.register(cards.CardKind("garden_journal", "garden", shareable=False))
    try:
        assert cards.shareable("garden_report") and not cards.shareable("garden_journal")
    finally:
        off()
        private()


def test_core_kinds_stay_on_their_list_and_unknown_kinds_are_not_shared():
    assert cards.shareable("weather") and cards.shareable("sources")
    for kind in ("capture", "ocr", "system", "text", "list", "kind_nobody_registered"):
        assert not cards.shareable(kind), kind
