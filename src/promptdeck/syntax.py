"""Lightweight regex tokenizer for fenced code blocks in PromptDeck cards."""

import re
from typing import NamedTuple


class Token(NamedTuple):
    """One syntax-highlighted token span inside a code block.

    Attributes
    ----------
    start : int
        Inclusive character offset in the joined code-block text.
    end : int
        Exclusive character offset in the joined code-block text.
    kind : str
        Semantic token category matching keys in ``RichTextPalette.syntax``
        (for example ``"keyword"``, ``"string"``, or ``"comment"``).
    """

    start: int
    end: int
    kind: str


LANGUAGE_ALIASES: dict[str, str] = {
    "py": "python",
    "python": "python",
    "python3": "python",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "fish": "shell",
    "shell": "shell",
    "console": "shell",
    "c": "clike",
    "h": "clike",
    "cpp": "clike",
    "c++": "clike",
    "cc": "clike",
    "cxx": "clike",
    "hpp": "clike",
    "rs": "clike",
    "rust": "clike",
    "go": "clike",
    "java": "clike",
    "js": "clike",
    "javascript": "clike",
    "ts": "clike",
    "typescript": "clike",
    "css": "clike",
    "json": "config",
    "toml": "config",
    "yaml": "config",
    "yml": "config",
    "ini": "config",
    "cfg": "config",
    "tex": "latex",
    "latex": "latex",
    "sql": "sql",
}

KEYWORDS: dict[str, str] = {
    "python": (
        "and|as|assert|async|await|break|class|continue|def|del|elif|else|except|"
        "False|finally|for|from|global|if|import|in|is|lambda|None|nonlocal|not|"
        "or|pass|raise|return|True|try|while|with|yield|match|case"
    ),
    "shell": (
        "if|then|elif|else|fi|for|in|do|done|while|until|case|esac|function|"
        "return|exit|local|export|unset|set|trap|readonly|shift|true|false"
    ),
    "clike": (
        "auto|bool|break|case|catch|char|class|const|constexpr|continue|default|"
        "delete|do|double|else|enum|export|extern|false|float|fn|for|func|if|"
        "impl|import|in|int|interface|let|long|match|mod|mut|namespace|new|null|"
        "nullptr|package|private|pub|public|return|self|short|signed|sizeof|"
        "static|struct|switch|template|this|throw|trait|true|try|type|typedef|"
        "typename|unsigned|use|using|var|virtual|void|while|yield|async|await"
    ),
    "config": "true|false|null|yes|no|on|off",
    "sql": (
        "SELECT|FROM|WHERE|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|"
        "DROP|ALTER|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|LIMIT|AS|AND|"
        "OR|NOT|NULL|DISTINCT|HAVING|UNION|INDEX"
    ),
}

TOKEN_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
        r"|(?P<decorator>@[A-Za-z_]\w*)"
        rf"|(?P<keyword>\b(?:{KEYWORDS['python']})\b)"
        r"|(?P<number>\b(?:0[xXbBoO][\da-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)"
        r"|(?P<func>\b[A-Za-z_]\w*(?=\s*\())"
    ),
    "clike": re.compile(
        r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"
        rf"|(?P<keyword>\b(?:{KEYWORDS['clike']})\b)"
        r"|(?P<type>\b[A-Z][A-Za-z0-9_]*\b)"
        r"|(?P<number>\b(?:0[xXbBoO][\da-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)"
        r"|(?P<func>\b[A-Za-z_]\w*(?=\s*\())"
    ),
    "shell": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'[^']*')"
        r"|(?P<var>\$(?:\{[^}]+\}|[A-Za-z_]\w*|\d|[?!@#$*]))"
        rf"|(?P<keyword>\b(?:{KEYWORDS['shell']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
    "config": re.compile(
        r"(?P<comment>#[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'[^']*')"
        r"|(?P<key>^\s*[A-Za-z0-9_.-]+(?=\s*[:=]))"
        rf"|(?P<keyword>\b(?:{KEYWORDS['config']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)",
        re.MULTILINE,
    ),
    "latex": re.compile(
        r"(?P<comment>%[^\n]*)"
        r"|(?P<keyword>\\[A-Za-z@]+)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
    "sql": re.compile(
        r"(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)"
        r"|(?P<string>'(?:''|[^'])*')"
        rf"|(?P<keyword>\b(?:{KEYWORDS['sql']})\b)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)",
        re.IGNORECASE,
    ),
    "generic": re.compile(
        r"(?P<comment>(?:#|//)[^\n]*)"
        r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)"
    ),
}


def resolve_language_family(raw_language: str) -> str:
    """Map a fenced code block language label to a tokenizer family.

    Parameters
    ----------
    raw_language : str
        Language tag from a Markdown code fence (for example ``"py"`` or
        ``"bash"``). Case and surrounding whitespace are ignored.

    Returns
    -------
    str
        Key in :data:`TOKEN_PATTERNS`, falling back to ``"generic"`` for
        unrecognized or empty language labels.
    """
    normalized = raw_language.strip().lower()
    return LANGUAGE_ALIASES.get(normalized, "generic")


def tokenize_code(code: str, raw_language: str) -> list[Token]:
    """Tokenize a code block into ordered, non-overlapping syntax spans.

    Parameters
    ----------
    code : str
        Full multi-line source text inside one fenced code block.
    raw_language : str
        Markdown fence language label used to pick a token grammar.

    Returns
    -------
    list[Token]
        Matched tokens in source order. Unrecognized languages still receive
        comment, string, and number highlighting through the generic grammar.
    """
    if not code:
        return []

    family = resolve_language_family(raw_language)
    pattern = TOKEN_PATTERNS[family]
    tokens: list[Token] = []

    for match in pattern.finditer(code):
        kind = match.lastgroup
        if kind is not None:
            tokens.append(Token(match.start(), match.end(), kind))

    return tokens
