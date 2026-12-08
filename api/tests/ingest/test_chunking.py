from decimal import Decimal

from app.connectors.documents import ProductDoc
from app.ingest.chunking import html_to_text, product_text, split_text


def test_html_is_reduced_to_readable_text() -> None:
    html = (
        "<h2>Care</h2><p>Machine   wash cold.</p>"
        "<script>alert(1)</script><ul><li>No bleach</li></ul>"
    )

    assert html_to_text(html) == "Care\n\nMachine wash cold.\n\nNo bleach"


def test_paragraphs_are_packed_without_exceeding_the_limit() -> None:
    text = "\n\n".join(["alpha " * 30, "beta " * 30, "gamma " * 30])

    chunks = split_text(text, max_chars=200)

    assert all(0 < len(chunk) <= 200 for chunk in chunks)
    assert " ".join(chunks).split() == text.split()


def test_a_long_paragraph_is_split_on_spaces() -> None:
    chunks = split_text("word " * 100, max_chars=60)

    assert all(len(chunk) <= 60 for chunk in chunks)
    assert all(not chunk.endswith("wor") for chunk in chunks)


def test_a_word_longer_than_the_limit_is_cut_hard_after_flushing_the_pending_chunk() -> None:
    chunks = split_text("short\n\n" + "x" * 25, max_chars=10)

    assert chunks == ["short", "x" * 10, "x" * 10, "x" * 5]


def _product(price_min: str | None, price_max: str | None) -> ProductDoc:
    return ProductDoc(
        external_id="wc:product:7",
        title="Linen shirt",
        description_html="<p>Breathable.</p>",
        handle="linen-shirt",
        price_min=Decimal(price_min) if price_min is not None else None,
        price_max=Decimal(price_max) if price_max is not None else None,
        available=True,
    )


def test_product_text_states_a_single_price_or_a_range() -> None:
    assert "Price: 20.00\n" in product_text(_product("20.00", "20.00"))
    assert "Price: 20.00 to 35.00\n" in product_text(_product("20.00", "35.00"))
    assert "Price" not in product_text(_product(None, None))


def test_product_text_with_only_a_lowest_price_says_from() -> None:
    # A WooCommerce variable product reports only its cheapest variation.
    body = product_text(_product("20.00", None))
    assert "Price: from 20.00\n" in body
    assert "None" not in body
