"""Greeting recording-disclosure tests.

A caller must hear, in words and BEFORE the beep, that the message
will be recorded and transcribed — the beep alone is not a safe
harbour everywhere (e.g. California, Smith v LoanMe). The disclosure
is baked into every default voicemail prompt, immediately before the
leave-a-message instruction, so the normal, night and repeat-caller
paths all carry it. GREETING_ES_DISCLOSURE=1 appends the same
disclosure in Spanish right after the English one.

Run: python -m pytest -q test_greeting_disclosure.py
"""

import os
import subprocess
import sys

# Force-set (not setdefault): the suite must be hermetic.
for _k, _v in {
    "TWILIO_ACCOUNT_SID": "ACtest123",
    "TWILIO_AUTH_TOKEN": "test_auth_token_12345",
    "TWILIO_NUMBER": "+15551234567",
    "OWNER_NUMBER": "+15557654321",
    "PUBLIC_BASE_URL": "https://test.example.com",
    "REQUIRE_SIGNATURE": "1",
}.items():
    os.environ[_k] = _v
for _k in (
    "GREETING_ES_DISCLOSURE",
    "VOICEMAIL_PROMPT_MESSAGE",
    "VOICEMAIL_AGAIN_MESSAGE",
    "GREETING_MESSAGE",
    "BUSINESS_NAME",
):
    os.environ.pop(_k, None)

import main  # noqa: E402

DISCLOSURE = (
    "Your message will be recorded and transcribed, including by an "
    "automated service, and shared with the business."
)
DISCLOSURE_ES = (
    "Su mensaje será grabado y transcrito, incluso por un servicio "
    "automatizado, y compartido con el negocio."
)
LEAVE = "Please leave a short message after the beep"


def test_disclosure_wording_is_exact():
    assert main.RECORDING_DISCLOSURE == DISCLOSURE
    assert main.RECORDING_DISCLOSURE_ES == DISCLOSURE_ES


def test_disclosure_precedes_leave_instruction_in_both_prompts():
    for prompt in (main.VOICEMAIL_PROMPT, main.VOICEMAIL_AGAIN_PROMPT):
        assert DISCLOSURE in prompt
        assert prompt.index(DISCLOSURE) < prompt.index(LEAVE)


def test_spanish_disclosure_absent_by_default():
    if main.GREETING_ES_DISCLOSURE:
        return  # ambient env opted in; the subprocess test covers both
    assert DISCLOSURE_ES not in main.VOICEMAIL_PROMPT
    assert DISCLOSURE_ES not in main.VOICEMAIL_AGAIN_PROMPT


def test_twiml_disclosure_spoken_before_record_on_all_paths():
    # Normal path (greeting + prompt) and night path (prompt alone):
    # in both, the disclosure is heard before the recorder starts.
    for greeting in (True, False):
        body = main._twiml_voicemail(
            greeting=greeting, prompt=main.VOICEMAIL_PROMPT
        ).body.decode()
        assert body.index(DISCLOSURE) < body.index(LEAVE) < body.index("<Record")
    # Repeat-caller path: the AGAIN prompt is the whole spoken text.
    body = main._twiml_voicemail(
        greeting=False, prompt=main.VOICEMAIL_AGAIN_PROMPT
    ).body.decode()
    assert body.index(DISCLOSURE) < body.index(LEAVE) < body.index("<Record")


def _import_main_with_flag(flag_value):
    env = dict(os.environ)
    env["GREETING_ES_DISCLOSURE"] = flag_value
    for k in ("VOICEMAIL_PROMPT_MESSAGE", "VOICEMAIL_AGAIN_MESSAGE"):
        env.pop(k, None)
    code = (
        "import main;"
        "print(main.GREETING_ES_DISCLOSURE);"
        "print(main.VOICEMAIL_PROMPT);"
        "print(main.VOICEMAIL_AGAIN_PROMPT)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=os.path.dirname(os.path.abspath(__file__)),
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_spanish_disclosure_appended_when_flag_on():
    out = _import_main_with_flag("1")
    lines = out.splitlines()
    assert lines[0] == "True"
    for prompt in lines[1:]:
        # English disclosure first, Spanish right after, both before
        # the leave-a-message instruction.
        assert prompt.index(DISCLOSURE) < prompt.index(DISCLOSURE_ES)
        assert prompt.index(DISCLOSURE_ES) < prompt.index(LEAVE)


def test_spanish_disclosure_absent_when_flag_off():
    out = _import_main_with_flag("0")
    lines = out.splitlines()
    assert lines[0] == "False"
    for prompt in lines[1:]:
        assert DISCLOSURE in prompt
        assert DISCLOSURE_ES not in prompt
