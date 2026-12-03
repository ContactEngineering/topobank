"""The category a categorical property value belongs to.

A categorical value is stored as the user typed it
(``Property.value_categorical``). Two values are the same category when they
have the same key: ``"Pass"``, ``"pass"`` and ``" PASS "`` are one category,
``"pass"``. The key is stored next to the value (``Property.category_key``),
so the database can group, compare and sort by category.

``category_key`` is the only implementation of the rule. Stored keys and the
class labels of trained models depend on it: changing it means recomputing
the stored keys (``manage.py repair_category_keys``), and models trained
before keep the labels they have.
"""

import unicodedata


def category_key(value: str) -> str:
    """The key of the category ``value`` belongs to.

    The value in Unicode normal form C, without whitespace at either end, in
    lowercase. Normal form C makes the two encodings of an accented letter
    (one character, or a letter and a combining accent) the same; it does not
    change how the text looks. Whitespace inside the value is kept. A value
    that is only whitespace has the empty key.
    """
    return unicodedata.normalize("NFC", value).strip().lower()
