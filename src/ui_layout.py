"""Small, display-independent helpers for translated UI labels."""


def control_positions(preferred, widths, right, gap=6):
    """Keep the original positions when possible; otherwise pack the controls."""
    if not preferred:
        return []
    positions = []
    end = preferred[0] - gap
    for x, width in zip(preferred, widths):
        x = max(x, end + gap)
        positions.append(x)
        end = x + width
    if end <= right:
        return positions

    positions = []
    x = 10
    for width in widths:
        positions.append(x)
        x += width + gap
    return positions if x - gap <= right else None


def wrap_text(text, width, measure, max_lines=None):
    """Wrap measured text, including long unbroken words such as ROM paths."""
    lines = []
    line = ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if measure(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
            line = ""
        for char in word:
            if line and measure(line + char) > width:
                lines.append(line)
                line = ""
            line += char
    if line or not lines:
        lines.append(line)
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        line = lines[-1]
        while line and measure(line + "…") > width:
            line = line[:-1]
        lines[-1] = line.rstrip() + "…"
    return lines
