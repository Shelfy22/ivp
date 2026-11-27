from .parsers import Block


def chunks(blocks, size=900, overlap=120):
    """Bounded recursive-separator splitting with overlap across incoming blocks."""
    if size <= overlap or overlap < 0:
        raise ValueError("Invalid chunk size/overlap")
    buffer, spans = "", []
    emitted = False
    for block in blocks:
        # Never append an unbounded page/paragraph to the buffer.
        incoming = block.text
        for start in range(0, len(incoming), size):
            piece = incoming[start : start + size]
            if start == 0 and buffer:
                piece = "\n" + piece
            spans.append((len(buffer), len(buffer) + len(piece), block.metadata))
            buffer += piece
            while len(buffer) > size:
                cut = size
                for sep in ("\n\n", "\n", ". ", "; ", " "):
                    pos = buffer.rfind(sep, max(overlap + 1, size // 2), size)
                    if pos >= 0:
                        cut = pos + len(sep)
                        break
                meta = next((m for a, b, m in spans if a < cut and b > overlap), {})
                yield Block(buffer[:cut], dict(meta))
                emitted = True
                shift = cut - overlap
                buffer = buffer[shift:]
                spans = [(max(0, a - shift), b - shift, m) for a, b, m in spans if b > shift]
    if buffer and (not emitted or len(buffer) > overlap):
        yield Block(buffer, dict(spans[-1][2]) if spans else {})
