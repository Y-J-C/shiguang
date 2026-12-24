"""Response limits shared by every item in one tool result."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ExposureBudget:
    max_excerpt_lines: int = 3
    max_excerpt_chars: int = 600
    max_title_chars: int = 96
    max_summary_chars: int = 2400

    def apply(self, name, result):
        lines, chars = self.max_excerpt_lines, self.max_excerpt_chars
        summary = self.max_summary_chars
        included = redacted = False

        def visit(item):
            nonlocal lines, chars, summary, included, redacted
            if isinstance(item, list):
                for row in item:
                    visit(row)
            elif isinstance(item, dict):
                redacted |= bool(item.get("redacted"))
                for key, value in item.items():
                    if isinstance(value, str) and key in ("window_title", "title", "summary"):
                        limit = summary if key == "summary" else min(summary, self.max_title_chars)
                        item[key] = value[:limit]
                        summary -= len(item[key])
                    elif isinstance(value, str) and key in ("text_excerpt", "excerpt", "text"):
                        clipped = "\n".join(value.splitlines()[:lines])[:chars]
                        lines -= clipped.count("\n") + 1 if clipped else 0
                        chars -= len(clipped)
                        included |= bool(clipped)
                        item[key] = clipped
                        if clipped != value:
                            if name == "evidence":
                                item.update(truncated=True, truncated_after=True)
                            elif name == "activity_summary":
                                item["text_truncated"] = True
                    else:
                        visit(value)

        visit(result)
        if name in ("evidence", "ocr_lines", "recent_context"):
            result["privacy"] = {"excerpt_included": included, "redacted": redacted}


def short_title(title, app, limit):
    if not title:
        return title
    suffix = re.escape((app or "").removesuffix(".exe"))
    if suffix:
        title = re.sub(r"\s+[-–—|]\s+" + suffix + r"\s*$", "", title, flags=re.I)
    return title.strip()[:limit]
