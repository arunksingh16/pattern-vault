"""Unit tests for pattern_vault.indexer.chunker.split_oversized_chunk.

These exercise the splitter directly against generated fixtures, independent of
the batch pipeline (covered separately in tests/test_index_phase_10_2.py).
"""

from pattern_vault.indexer.chunker import CodeChunk, split_oversized_chunk


def _lines_of(chunk: CodeChunk) -> list[str]:
    return chunk.code.split("\n")


def test_split_class_over_limit_yields_methods_with_correct_line_ranges():
    method_count = 40
    source_lines = ["class Big:"]
    for index in range(method_count):
        source_lines.append(f"    def method_{index}(self):")
        source_lines.append(f"        return {index}")
        source_lines.append("")
    code = "\n".join(source_lines) + "\n"
    chunk = CodeChunk(
        symbol_name="Big",
        symbol_type="class",
        code=code,
        file_path="service.py",
        language="python",
        line_start=1,
        line_end=len(source_lines),
    )

    pieces = split_oversized_chunk(chunk, max_chars=400)

    assert len(pieces) == method_count
    assert all(piece.symbol_type == "function" for piece in pieces)
    assert all(len(piece.code) <= 400 for piece in pieces)
    for index, piece in enumerate(pieces):
        assert piece.symbol_name == f"Big.method_{index}"
        # line_start/line_end must point at the actual method in the original source.
        assert source_lines[piece.line_start - 1].strip() == f"def method_{index}(self):"
        assert source_lines[piece.line_end - 1].strip() == f"return {index}"


def test_split_single_function_into_consecutive_pieces_without_loss():
    body_lines = []
    for index in range(300):
        body_lines.append(f"    x_{index} = {index}")
        if index % 15 == 0:
            body_lines.append("")
    source_lines = ["def big():"] + body_lines + ["    return x_0"]
    code = "\n".join(source_lines)
    chunk = CodeChunk(
        symbol_name="big",
        symbol_type="function",
        code=code,
        file_path="service.py",
        language="python",
        line_start=5,  # not starting at line 1, to prove offsets are absolute
        line_end=5 + len(source_lines) - 1,
    )

    pieces = split_oversized_chunk(chunk, max_chars=200)

    assert len(pieces) > 1
    assert all(len(piece.code) <= 200 for piece in pieces)

    # Pieces must be consecutive: no gap, no overlap, first/last match the original range.
    assert pieces[0].line_start == chunk.line_start
    assert pieces[-1].line_end == chunk.line_end
    for first, second in zip(pieces, pieces[1:]):
        assert second.line_start == first.line_end + 1

    # No line lost or duplicated: concatenating pieces in order must reproduce the original text.
    reconstructed = "\n".join(piece.code for piece in pieces)
    assert reconstructed == code


def test_unsplittable_single_huge_line_is_returned_unchanged_and_still_oversized():
    huge_line = "x = " + "1" * 5_000
    code = f"def f():\n    {huge_line}\n    return 1\n"
    chunk = CodeChunk(
        symbol_name="f",
        symbol_type="function",
        code=code,
        file_path="service.py",
        language="python",
        line_start=10,
        line_end=12,
    )

    pieces = split_oversized_chunk(chunk, max_chars=1000)

    # The short header/return lines split off and fit; the huge line can't shrink further
    # without cutting mid-line, so it comes back as its own oversized piece.
    oversized = [piece for piece in pieces if len(piece.code) > 1000]
    fitting = [piece for piece in pieces if len(piece.code) <= 1000]
    assert len(oversized) == 1
    assert oversized[0].code == f"    {huge_line}"
    assert oversized[0].line_start == 11
    assert len(fitting) == 2


def test_chunk_already_under_limit_is_returned_as_is():
    chunk = CodeChunk(
        symbol_name="small",
        symbol_type="function",
        code="def small():\n    return 1\n",
        file_path="service.py",
        language="python",
        line_start=1,
        line_end=2,
    )

    assert split_oversized_chunk(chunk, max_chars=1000) == [chunk]
