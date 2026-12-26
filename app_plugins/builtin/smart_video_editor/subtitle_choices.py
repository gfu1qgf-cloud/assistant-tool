"""Per-block subtitle decisions, separate from source text and recognition."""
import math


def choices_for_clip(clip):
    """A whole-clip manual rewrite takes priority over block choices."""
    if clip.get("manual_text_override"):
        return []
    result = []
    for choice in clip.get("subtitle_choices", []) or []:
        if not isinstance(choice, dict):
            continue
        try:
            first, last = choice["first"], choice["last"]
            start, end = float(choice["start"]), float(choice["end"])
            text = choice["text"]
        except (KeyError, TypeError, ValueError):
            continue
        if (type(first) is int and type(last) is int and 0 <= first <= last
                and isinstance(choice["start"], (int, float)) and isinstance(choice["end"], (int, float))
                and math.isfinite(start) and math.isfinite(end) and 0 <= start < end
                and isinstance(text, str) and text.strip()):
            result.append(choice)
    return sorted(result, key=lambda item: item["first"])


def has_retained_audio(clip, choice):
    return any(min(choice["end"], right) - max(choice["start"], left) > .001
               for left, right in clip.get("kept_ranges", []))


def word_sections(words, choices, index_key):
    """Yield unchanged runs and isolated replacement blocks in word order."""
    if not choices:
        yield words, None
        return
    remaining = list(words)
    for choice in choices:
        left, right = choice["first"], choice["last"]
        before = [word for word in remaining if word.get(index_key) is not None and word[index_key] < left]
        if before:
            yield before, None
        remaining = [word for word in remaining if word.get(index_key) is not None and word[index_key] > right]
        yield [], choice
    if remaining:
        yield remaining, None


def splice_script(records, lines, choices):
    """Retain exact original slices outside the chosen words."""
    positions = {record["word_index"]: record for record in records}
    valid = [(positions[item["first"]], positions[item["last"]], text)
             for item, text in choices if item["first"] in positions and item["last"] in positions]
    if not valid or not lines:
        return None
    offsets = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line) + 1
    original = "\n".join(lines)
    def bounds(record, edge):
        return offsets[record["line_index"]] + record[edge]
    first, last = records[0], records[-1]
    start = offsets[first["line_index"]] if first["is_first_in_line"] else bounds(first, "char_start")
    end = bounds(last, "char_end")
    while end < len(original) and original[end] != "\n" and not original[end].isalnum():
        end += 1
    pieces = []
    for left, right, text in sorted(valid, key=lambda item: item[0]["word_index"]):
        left_pos, right_pos = bounds(left, "char_start"), bounds(right, "char_end")
        if left_pos < start:
            continue
        pieces.append(original[start:left_pos])
        punctuation = ",.;:!?…。、！？"
        if not text or text[-1] in punctuation:
            while right_pos < end and original[right_pos] in punctuation:
                right_pos += 1
        pieces.append(text)
        start = right_pos
    pieces.append(original[start:end])
    return "".join(pieces).strip()
