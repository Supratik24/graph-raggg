from __future__ import annotations

from typing import Any

PROMPT_SECTIONS = (
    "## Role / Domain",
    "## Primary Goal",
    "## Behavior Rules",
    "## Task Workflow",
    "## Special Instructions",
    "## Output Format",
)


def has_required_prompt_sections(prompt: str) -> bool:
    return all(section in prompt for section in PROMPT_SECTIONS)


def untrusted(label: str, text: str) -> str:
    """Wrap third-party text (uploads, web pages) so the model treats it as data.

    Any closing tag inside the text is neutralised so it cannot break out.
    """
    safe = (text or "").replace("</untrusted", "<\u200b/untrusted")
    return f'<untrusted source="{label}">\n{safe}\n</untrusted>'


def message(role: str, content: Any) -> dict[str, Any]:
    return {"role": role, "content": content}
