"""QA 分块中的代码围栏不会产生虚假的问答。"""

import pytest

from yuxi.modules.knowledge.chunking.dispatcher import chunk_markdown


@pytest.mark.parametrize("marker", ["`", "~"])
@pytest.mark.parametrize("style", ["prefix", "heading"])
@pytest.mark.parametrize("inner", ["shorter", "trailing_text"])
def test_fenced_examples_remain_in_the_answer(marker, style, inner):
    if style == "prefix":
        question, answer = "Q: First?", "A: Example:"
        example_question, example_answer = "Q: Code, not a question", "A: Code, not an answer"
        next_question, next_answer = "Q: Second?", "A: Real answer."
    else:
        question, answer = "# First?", "Example:"
        example_question, example_answer = "# Code, not a heading", "Code body"
        next_question, next_answer = "# Second?", "Real answer."

    opening = marker * 4 + "markdown"
    nested = marker * 3 if inner == "shorter" else marker * 4 + "example"
    # A real close can be longer than the opening fence, with trailing spaces.
    closing = marker * 5 + "  "
    lines = [question, answer, opening, nested, example_question, example_answer, closing, next_question, next_answer]
    source = "\n".join(lines)

    records = chunk_markdown(source, "file", "faq.md", {"chunk_preset_id": "qa"})

    assert len(records) == 2
    assert records[0]["content"] == "问题：First?\t回答：" + "\n".join(
        ["Example:", opening, nested, example_question, example_answer, closing.rstrip()]
    )
    assert records[0]["start_line"] == 1
    assert records[0]["end_line"] == 7
    assert records[1]["content"] == "问题：Second?\t回答：Real answer."
    assert records[1]["start_line"] == 8
    assert records[1]["end_line"] == 9


@pytest.mark.parametrize("marker", ["`", "~"])
def test_ordinary_fence_still_closes(marker):
    fence = marker * 3
    source = f"Q: One?\nA: Intro\n{fence}python\nQ: literal\n{fence}\nQ: Two?\nA: Other"
    records = chunk_markdown(source, "file", "faq.md", {"chunk_preset_id": "qa"})
    assert [record["content"] for record in records] == [
        f"问题：One?\t回答：Intro\n{fence}python\nQ: literal\n{fence}",
        "问题：Two?\t回答：Other",
    ]
