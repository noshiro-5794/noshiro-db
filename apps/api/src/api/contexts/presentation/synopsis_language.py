"""Script checks shared by Japanese AI synopsis validation and reuse."""

import re
from unicodedata import normalize

JAPANESE_KANA = "[\u3041-\u3096\u30a1-\u30fa]"
SYNOPSIS_LANGUAGE_SQL = """
    ({prefix}description_text='' OR split_part(lower({prefix}language),'-',1)<>'ja'
      OR normalize({prefix}description_text,NFKC) ~ :kana_pattern)
"""


def passes_japanese_script_check(language: str, description: str) -> bool:
    return (
        not description
        or language.split("-", 1)[0].lower() != "ja"
        or re.search(JAPANESE_KANA, normalize("NFKC", description)) is not None
    )
