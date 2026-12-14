import hashlib
import json

import anyio
import httpx
from test_bot import echo_llm, make_bot, recording_telegram, update
from test_mcp import client

from cartiq import prompts

# sha256 of the prompt strings as they were hard-coded in bot.py (wording freeze).
PREVIOUS_SHA256 = {
    "SYSTEM_PROMPT": "ef70536281d0078bd619bbced3c7e85bb0c0bb487f9c218df6fc5507984ae359",
    "WRITE_PROMPT": "a5ae972d2fd7cecb0602e4dded574c72c714388322938b52fe7e54095c674a31",
    "REVIEW_PROMPT": "8e5bf0b00b4af733f87cf359eee7898266fa2a68f1724bbc3af9076df3e989b7",
    "OFFERS_PROMPT": "16ab57f953f5f1c11dba0202c7f8f2ffba181307c5338a204954cc8f22ca2f42",
    "LIST_PROMPT": "e4cb636ac86d0f47407b3442db78fb4eb1bca5481cccb331f1d3afd4715afe7a",
}


def test_prompts_load_unchanged_and_version_is_an_integer():
    for name, digest in PREVIOUS_SHA256.items():
        text = getattr(prompts, name)
        assert hashlib.sha256(text.encode()).hexdigest() == digest, name
    assert prompts.PROMPT_VERSION >= 1


def run_turn(db, llm, caplog):
    async def run():
        async with client(db) as session:
            await make_bot(
                session, llm, recording_telegram([]), db, fallback_model="fallback"
            ).handle_update(update())

    with caplog.at_level("INFO", logger="cartiq.bot"):
        anyio.run(run)
    return [r.getMessage() for r in caplog.records if "chat turn" in r.getMessage()]


def test_turn_records_prompt_version_and_model(db, caplog):
    lines = run_turn(db, echo_llm([]), caplog)
    assert len(lines) == 1
    assert f"prompt_version={prompts.PROMPT_VERSION}" in lines[0]
    assert "owner=test-owner" in lines[0]
    assert "Respuesta" not in lines[0]


def test_turn_records_the_fallback_model_that_answered(db, caplog):
    seen = []

    def llm(request):
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model != "fallback":
            return httpx.Response(500)
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    lines = run_turn(db, llm, caplog)
    assert seen[-1] == "fallback"
    assert len(lines) == 1 and "model=fallback" in lines[0]
