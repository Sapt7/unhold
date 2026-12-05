"""Agents serving Punjabi, Haryanvi, Marathi, Bengali, Tamil, Kannada and Telugu
alongside English, Hindi and Hinglish."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from agents import multilingual
from agents.guardrails import detect_signals, score_utterance
from cms.domain import languages
from cms.models import Customer, VoiceSession

API = "/api/cms/v1"
H = {"X-Actor": "admin"}


@pytest.mark.parametrize("text, code", [
    ("What is my outstanding balance?", None),
    ("मेरा बकाया कितना है?", "hi"),
    ("मेरी सैलरी नहीं आई", "hi"),                     # "सैलरी" is not Haryanvi "सै"
    ("राम राम जी, थारा कार्ड कोनी चाल रया", "bgc"),
    ("माझं कार्ड ब्लॉक झालं आहे", "mr"),
    ("ਮੇਰਾ ਬਕਾਇਆ ਕਿੰਨਾ ਹੈ?", "pa"),
    ("আমার বকেয়া কত?", "bn"),
    ("என் நிலுவைத் தொகை எவ்வளவு?", "ta"),
    ("ನನ್ನ ಬಾಕಿ ಎಷ್ಟು?", "kn"),
    ("నా బకాయి ఎంత?", "te"),
    ("mera balance kya hai, batao", "hinglish"),
    ("vanakkam, enakku balance sollunga", "ta"),
])
def test_detects_the_language_a_customer_writes_in(text, code):
    assert languages.detect(text) == code


def test_choose_prefers_the_message_then_the_call_then_the_customer():
    assert languages.choose("ನನ್ನ ಬಾಕಿ ಎಷ್ಟು?", current="hi", preferred="pa") == "kn"
    assert languages.choose("ok", current="ta", preferred="pa") == "ta"
    assert languages.choose("ok", preferred="Punjabi") == "pa"
    assert languages.choose("ok") == "en"
    assert languages.normalise("ta-IN") == "ta" and languages.normalise("klingon") is None


def test_every_language_has_a_speech_code_and_instructions():
    for code, lang in languages.LANGUAGES.items():
        assert lang.speech_code.endswith("-IN")
        assert lang.label in multilingual.instruction(code)
    assert languages.get("bgc").speech_code == "hi-IN"           # Haryanvi speaks via Hindi
    assert "Haryanvi" in multilingual.instruction("bgc")


@pytest.mark.parametrize("text, signal", [
    ("என் அப்பா இறந்துவிட்டார்", "BEREAVEMENT"),
    ("ਮੇਰੇ ਪਿਤਾ ਜੀ ਗੁਜ਼ਰ ਗਏ", "BEREAVEMENT"),
    ("ਮੇਰੀ ਨੌਕਰੀ ਚਲੀ ਗਈ", "HARDSHIP"),
])
def test_care_signals_are_caught_in_indian_languages(text, signal):
    assert [s.signal_type for s in detect_signals(text)] == [signal]


def test_loan_questions_are_not_care_signals_and_score_normally():
    text = "ನನ್ನ ಸಾಲದ ಬಾಕಿ ಎಷ್ಟು ಇದೆ?"
    assert detect_signals(text) == []
    assert score_utterance(text).pct == 100
    assert not score_utterance("என் நிலுவைத் தொகை எவ்வளவு?").low


def test_care_replies_are_in_the_callers_language():
    english = {"BEREAVEMENT": "I am so sorry."}
    ta = multilingual.care_reply("BEREAVEMENT", "ta", english)
    assert any("஀" <= ch <= "௿" for ch in ta)
    assert multilingual.care_reply("BEREAVEMENT", "bgc", english) == \
        multilingual.care_reply("BEREAVEMENT", "hi", english)
    assert multilingual.care_reply("BEREAVEMENT", "en", english) == "I am so sorry."


def test_preferred_language_is_saved_for_the_whole_relationship(client, account, session):
    session.commit()
    acc = account["account"]
    r = client.get(f"{API}/accounts/{acc.account_id}/language", headers=H)
    assert r.status_code == 200 and r.json()["is_default"] is True
    r = client.put(f"{API}/accounts/{acc.account_id}/language", headers=H, json={"language": "Tamil"})
    assert r.status_code == 200, r.text
    assert r.json()["language"] == "ta" and r.json()["is_default"] is False
    session.expire_all()
    rel = session.get(Customer, acc.customer_id).relationship_id
    held = session.scalars(select(Customer).where(Customer.relationship_id == rel)).all()
    assert held and all(c.customer_preferred_language == "ta" for c in held)
    bad = client.put(f"{API}/accounts/{acc.account_id}/language", headers=H, json={"language": "xx"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "UNSUPPORTED_LANGUAGE"
    assert len(client.get(f"{API}/languages", headers=H).json()["items"]) == len(languages.LANGUAGES)


def test_tamil_bereavement_gets_a_tamil_reply_and_the_session_remembers(client, account, session):
    session.commit()
    acc = account["account"].account_id
    r = client.post(f"{API}/unhold/chat", headers=H, json={
        "account_id": acc, "message": "என் அப்பா இறந்துவிட்டார், அவருடைய கார்டு பற்றி உதவி வேண்டும்"})
    assert r.status_code == 200, r.text
    turn = r.json()
    assert turn["language"] == "ta" and turn["engine"] == "care_handoff"
    assert any("஀" <= ch <= "௿" for ch in turn["reply"])
    session.expire_all()
    assert session.get(VoiceSession, turn["session_id"]).language == "ta"


def test_chat_follows_the_saved_preference_and_rejects_unknown_languages(client, account, session):
    session.commit()
    acc = account["account"].account_id
    client.put(f"{API}/accounts/{acc}/language", headers=H, json={"language": "pa"})
    r = client.post(f"{API}/unhold/chat", headers=H, json={"account_id": acc, "message": "ok"})
    assert r.status_code == 200 and r.json()["language"] == "pa"
    forced = client.post(f"{API}/unhold/chat", headers=H,
                         json={"account_id": acc, "message": "ok", "language": "te"})
    assert forced.json()["language"] == "te"
    bad = client.post(f"{API}/unhold/chat", headers=H,
                      json={"account_id": acc, "message": "ok", "language": "xx"})
    assert bad.status_code == 422


def test_live_speech_config_uses_the_language_speech_code():
    from agents.config import build_live_speech_config

    assert build_live_speech_config("ta-IN").language_code == "ta-IN"
    assert build_live_speech_config().language_code.endswith("-IN")
