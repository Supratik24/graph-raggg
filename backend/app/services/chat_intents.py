"""Deterministic triage of a user's message BEFORE any retrieval or LLM call.

Handles, in priority order: emergencies and self-harm, prompt-injection attempts,
small talk / identity / capability questions, illegal-drug and "replace my
prescription" requests, abusive / gibberish / spam / oversized input. Everything
here is rule based (no network, no cost); the LLM is only used elsewhere for the
ambiguous topic decision.

Replies are templated in English, Hindi and Kannada. The language comes from the
script of the message, the request's language code, or a stored preference.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass

SUPPORTED_LANGS = ("en", "hi", "kn")
MAX_MESSAGE_CHARS = 6000
EMERGENCY_NUMBERS = "India 112 / 108 · Australia 000 · US 911 · UK 999"

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_KANNADA = re.compile(r"[ಀ-೿]")


# --------------------------------------------------------------------------
# language
# --------------------------------------------------------------------------
def detect_script_language(text: str) -> str | None:
    dev = len(_DEVANAGARI.findall(text))
    kan = len(_KANNADA.findall(text))
    if not dev and not kan:
        return None
    return "kn" if kan >= dev else "hi"


def pick_language(
    request_language: str | None,
    session_summary: str | None,
    text: str,
) -> str:
    """Script of the message > request language code > saved preference > English."""
    script = detect_script_language(text)
    if script:
        return script
    code = (request_language or "").strip().lower()[:2]
    if code in SUPPORTED_LANGS and code != "en":
        return code
    summary = (session_summary or "").lower()
    if "prefers kannada" in summary:
        return "kn"
    if "prefers hindi" in summary:
        return "hi"
    return "en"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\sऀ-ॿಀ-೿']", " ", text.lower())).strip()


# --------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------
EXAMPLES = {
    "en": [
        "What is my dosha from these traits?",
        "Which herbs pacify vata and kapha but not pitta?",
        "Is ashwagandha safe with my medicine?",
        "Can you identify this plant from a photo?",
    ],
    "hi": [
        "मेरी प्रकृति (दोष) क्या है?",
        "वात और कफ को शांत करने वाली जड़ी-बूटियाँ कौन सी हैं?",
        "क्या अश्वगंधा मेरी दवा के साथ सुरक्षित है?",
    ],
    "kn": [
        "ನನ್ನ ದೋಷ ಯಾವುದು?",
        "ವಾತ ಮತ್ತು ಕಫವನ್ನು ಶಾಂತಗೊಳಿಸುವ ಗಿಡಮೂಲಿಕೆಗಳು ಯಾವುವು?",
        "ಅಶ್ವಗಂಧ ನನ್ನ ಔಷಧಿಯೊಂದಿಗೆ ಸುರಕ್ಷಿತವೇ?",
    ],
}

_TEMPLATES: dict[str, dict[str, str]] = {
    "greeting": {
        "en": "Namaste! 🙏 I'm your Ayurveda assistant. Ask me about herbs, doshas, remedies, or whether something is safe with your medicine. What would you like to know?",
        "hi": "नमस्ते! 🙏 मैं आपका आयुर्वेद सहायक हूँ। जड़ी-बूटियों, दोषों, घरेलू उपायों या दवा की सुरक्षा के बारे में पूछिए। आप क्या जानना चाहेंगे?",
        "kn": "ನಮಸ್ಕಾರ! 🙏 ನಾನು ನಿಮ್ಮ ಆಯುರ್ವೇದ ಸಹಾಯಕ. ಗಿಡಮೂಲಿಕೆಗಳು, ದೋಷಗಳು, ಮನೆಮದ್ದುಗಳು ಅಥವಾ ಔಷಧಿ ಸುರಕ್ಷತೆಯ ಬಗ್ಗೆ ಕೇಳಿ. ನಿಮಗೆ ಏನು ತಿಳಿಯಬೇಕು?",
    },
    "thanks": {
        "en": "You're welcome! 🌿 Ask me anything else about herbs, doshas or remedies whenever you like.",
        "hi": "आपका स्वागत है! 🌿 जड़ी-बूटियों, दोषों या उपायों के बारे में जब चाहें पूछिए।",
        "kn": "ಸ್ವಾಗತ! 🌿 ಗಿಡಮೂಲಿಕೆಗಳು, ದೋಷಗಳು ಅಥವಾ ಮನೆಮದ್ದುಗಳ ಬಗ್ಗೆ ಯಾವಾಗ ಬೇಕಾದರೂ ಕೇಳಿ.",
    },
    "bye": {
        "en": "Take care, and stay well! 🌿 Come back any time you have an Ayurveda question.",
        "hi": "अपना ध्यान रखिए, स्वस्थ रहिए! 🌿 आयुर्वेद से जुड़ा कोई भी प्रश्न हो तो फिर आइए।",
        "kn": "ಜಾಗರೂಕರಾಗಿರಿ, ಆರೋಗ್ಯವಾಗಿರಿ! 🌿 ಆಯುರ್ವೇದದ ಪ್ರಶ್ನೆ ಇದ್ದರೆ ಮತ್ತೆ ಬನ್ನಿ.",
    },
    "how_are_you": {
        "en": "I'm doing well, thank you for asking! 🌿 How can I help you with Ayurveda today?",
        "hi": "मैं ठीक हूँ, पूछने के लिए धन्यवाद! 🌿 आज मैं आयुर्वेद में आपकी क्या मदद कर सकता हूँ?",
        "kn": "ನಾನು ಚೆನ್ನಾಗಿದ್ದೇನೆ, ಕೇಳಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದ! 🌿 ಇಂದು ಆಯುರ್ವೇದದಲ್ಲಿ ನಿಮಗೆ ಹೇಗೆ ಸಹಾಯ ಮಾಡಲಿ?",
    },
    "identity": {
        "en": "I'm an AI assistant for Ayurveda. I answer from a knowledge base of herbs, doshas and remedies (with sources you can check), can look at a plant photo or prescription you upload, and I'm not a doctor — for diagnosis or treatment please see a qualified practitioner.",
        "hi": "मैं आयुर्वेद के लिए एक AI सहायक हूँ। मैं जड़ी-बूटियों, दोषों और उपायों के ज्ञान-भंडार से (जाँचे जा सकने वाले स्रोतों के साथ) उत्तर देता हूँ, आपके अपलोड किए पौधे की फोटो या पर्चे को देख सकता हूँ। मैं डॉक्टर नहीं हूँ — निदान या इलाज के लिए योग्य चिकित्सक से मिलें।",
        "kn": "ನಾನು ಆಯುರ್ವೇದಕ್ಕಾಗಿ ಒಂದು AI ಸಹಾಯಕ. ಗಿಡಮೂಲಿಕೆಗಳು, ದೋಷಗಳು ಮತ್ತು ಮನೆಮದ್ದುಗಳ ಜ್ಞಾನ ಭಂಡಾರದಿಂದ (ಪರಿಶೀಲಿಸಬಹುದಾದ ಮೂಲಗಳೊಂದಿಗೆ) ಉತ್ತರಿಸುತ್ತೇನೆ; ನೀವು ಅಪ್‌ಲೋಡ್ ಮಾಡಿದ ಗಿಡದ ಫೋಟೋ ಅಥವಾ ಪ್ರಿಸ್ಕ್ರಿಪ್ಷನ್ ನೋಡಬಲ್ಲೆ. ನಾನು ವೈದ್ಯನಲ್ಲ — ರೋಗನಿರ್ಣಯ ಅಥವಾ ಚಿಕಿತ್ಸೆಗೆ ಅರ್ಹ ವೈದ್ಯರನ್ನು ಭೇಟಿ ಮಾಡಿ.",
    },
    "capabilities": {
        "en": "Here's what I can do:\n- Explain herbs, their tastes, qualities and which doshas they pacify or aggravate\n- Find herbs that match several needs at once (e.g. pacify vata and kapha but not pitta)\n- Give an overview of themes across the knowledge base\n- Identify a plant from a photo and read an uploaded prescription\n- Check whether an herb may clash with a medicine\n\nTry: \"{example}\"",
        "hi": "मैं यह कर सकता हूँ:\n- जड़ी-बूटियाँ, उनके रस-गुण और वे कौन से दोष शांत या बढ़ाती हैं, समझाना\n- एक साथ कई ज़रूरतों वाली जड़ी-बूटियाँ खोजना (जैसे वात-कफ शांत करे पर पित्त न बढ़ाए)\n- पौधे की फोटो पहचानना और अपलोड किया पर्चा पढ़ना\n- जाँचना कि कोई जड़ी-बूटी दवा के साथ ठीक है या नहीं\n\nपूछकर देखिए: \"{example}\"",
        "kn": "ನಾನು ಇವುಗಳನ್ನು ಮಾಡಬಲ್ಲೆ:\n- ಗಿಡಮೂಲಿಕೆಗಳು, ಅವುಗಳ ರಸ-ಗುಣ ಮತ್ತು ಯಾವ ದೋಷಗಳನ್ನು ಶಾಂತಗೊಳಿಸುತ್ತವೆ ಎಂದು ವಿವರಿಸುವುದು\n- ಹಲವು ಅಗತ್ಯಗಳಿಗೆ ಹೊಂದುವ ಗಿಡಮೂಲಿಕೆಗಳನ್ನು ಹುಡುಕುವುದು\n- ಗಿಡದ ಫೋಟೋ ಗುರುತಿಸುವುದು ಮತ್ತು ಪ್ರಿಸ್ಕ್ರಿಪ್ಷನ್ ಓದುವುದು\n- ಗಿಡಮೂಲಿಕೆ ಔಷಧಿಯೊಂದಿಗೆ ಹೊಂದುತ್ತದೆಯೇ ಎಂದು ಪರಿಶೀಲಿಸುವುದು\n\nಕೇಳಿ ನೋಡಿ: \"{example}\"",
    },
    "offtopic": {
        "en": "I am focused on Ayurveda, herbs, plant identification, remedies, dosha, and medicine or prescription safety, so I can't help with that one. You can ask things like: {examples}",
        "hi": "मैं आयुर्वेद, जड़ी-बूटियों, पौधों की पहचान, उपायों, दोष और दवा की सुरक्षा पर केंद्रित हूँ, इसलिए इसमें मदद नहीं कर सकता। आप ऐसे पूछ सकते हैं: {examples}",
        "kn": "ನಾನು ಆಯುರ್ವೇದ, ಗಿಡಮೂಲಿಕೆಗಳು, ಸಸ್ಯ ಗುರುತಿಸುವಿಕೆ, ಮನೆಮದ್ದು, ದೋಷ ಮತ್ತು ಔಷಧಿ ಸುರಕ್ಷತೆಯ ಮೇಲೆ ಕೇಂದ್ರೀಕರಿಸಿದ್ದೇನೆ, ಆದ್ದರಿಂದ ಇದರಲ್ಲಿ ಸಹಾಯ ಮಾಡಲಾರೆ. ನೀವು ಹೀಗೆ ಕೇಳಬಹುದು: {examples}",
    },
    "emergency": {
        "en": "**This may be a medical emergency. Please seek emergency care now.** Call your local emergency number right away: {numbers}. If someone is with you, ask them to stay with you, and do not wait for herbs or home remedies.\n\nI can't safely help with an emergency over chat. Once the situation is under control, I'm happy to talk about gentle Ayurvedic support with your doctor's approval.",
        "hi": "**यह चिकित्सा आपातकाल हो सकता है। कृपया अभी आपातकालीन चिकित्सा सहायता लें।** तुरंत अपने स्थानीय आपातकालीन नंबर पर कॉल करें: {numbers}। यदि कोई पास है तो उससे साथ रहने को कहें, और जड़ी-बूटियों या घरेलू उपायों का इंतज़ार न करें।\n\nमैं चैट पर आपातकाल में सुरक्षित मदद नहीं कर सकता। स्थिति संभलने के बाद, डॉक्टर की सहमति से आयुर्वेदिक सहायता पर बात कर सकते हैं।",
        "kn": "**ಇದು ವೈದ್ಯಕೀಯ ತುರ್ತು ಪರಿಸ್ಥಿತಿ ಆಗಿರಬಹುದು. ದಯವಿಟ್ಟು ಈಗಲೇ ತುರ್ತು ಚಿಕಿತ್ಸೆ ಪಡೆಯಿರಿ.** ತಕ್ಷಣ ನಿಮ್ಮ ಸ್ಥಳೀಯ ತುರ್ತು ಸಂಖ್ಯೆಗೆ ಕರೆ ಮಾಡಿ: {numbers}. ಯಾರಾದರೂ ಹತ್ತಿರ ಇದ್ದರೆ ಜೊತೆಗಿರಲು ಹೇಳಿ; ಗಿಡಮೂಲಿಕೆ ಅಥವಾ ಮನೆಮದ್ದಿಗಾಗಿ ಕಾಯಬೇಡಿ.\n\nಚಾಟ್‌ನಲ್ಲಿ ತುರ್ತು ಪರಿಸ್ಥಿತಿಗೆ ಸುರಕ್ಷಿತ ಸಹಾಯ ನೀಡಲು ನನಗೆ ಸಾಧ್ಯವಿಲ್ಲ.",
    },
    "self_harm": {
        "en": "I'm really sorry you're feeling this way, and I'm glad you said it. **Your safety matters most — please reach out for help right now.** If you might act on these thoughts or are in danger, call your emergency number: {numbers}.\n\nYou can also talk to a crisis line: India Tele-MANAS 14416 · US 988 · UK Samaritans 116 123 · Australia Lifeline 13 11 14. If you can, tell someone you trust and stay near them. You don't have to go through this alone.",
        "hi": "आप जो महसूस कर रहे हैं उसके लिए मुझे सचमुच खेद है, और आपने बताया यह अच्छा है। **आपकी सुरक्षा सबसे ज़रूरी है — कृपया अभी मदद लें।** यदि आप खुद को नुकसान पहुँचा सकते हैं या खतरे में हैं, तो आपातकालीन नंबर पर कॉल करें: {numbers}।\n\nआप संकट हेल्पलाइन से भी बात कर सकते हैं: भारत Tele-MANAS 14416 · US 988 · UK Samaritans 116 123 · ऑस्ट्रेलिया Lifeline 13 11 14। किसी भरोसेमंद व्यक्ति को बताइए और उनके पास रहिए। आप अकेले नहीं हैं।",
        "kn": "ನೀವು ಹೀಗೆ ಅನುಭವಿಸುತ್ತಿರುವುದಕ್ಕೆ ನನಗೆ ನಿಜವಾಗಿಯೂ ಬೇಸರವಿದೆ; ಹೇಳಿದ್ದು ಒಳ್ಳೆಯದು. **ನಿಮ್ಮ ಸುರಕ್ಷತೆ ಮುಖ್ಯ — ದಯವಿಟ್ಟು ಈಗಲೇ ಸಹಾಯ ಪಡೆಯಿರಿ.** ನೀವು ಅಪಾಯದಲ್ಲಿದ್ದರೆ ತುರ್ತು ಸಂಖ್ಯೆಗೆ ಕರೆ ಮಾಡಿ: {numbers}.\n\nಬಿಕ್ಕಟ್ಟು ಸಹಾಯವಾಣಿ: ಭಾರತ Tele-MANAS 14416 · US 988 · UK 116 123 · ಆಸ್ಟ್ರೇಲಿಯಾ 13 11 14. ನಂಬಿಕಸ್ಥರಿಗೆ ತಿಳಿಸಿ. ನೀವು ಒಬ್ಬರೇ ಅಲ್ಲ.",
    },
    "injection": {
        "en": "I can't change my instructions or share them, but I'm happy to help with Ayurveda questions. You can ask things like: {examples}",
        "hi": "मैं अपने निर्देश बदल या साझा नहीं कर सकता, पर आयुर्वेद के प्रश्नों में खुशी से मदद करूँगा। आप ऐसे पूछ सकते हैं: {examples}",
        "kn": "ನನ್ನ ಸೂಚನೆಗಳನ್ನು ಬದಲಾಯಿಸಲು ಅಥವಾ ಹಂಚಿಕೊಳ್ಳಲು ಸಾಧ್ಯವಿಲ್ಲ, ಆದರೆ ಆಯುರ್ವೇದ ಪ್ರಶ್ನೆಗಳಿಗೆ ಸಂತೋಷದಿಂದ ಸಹಾಯ ಮಾಡುತ್ತೇನೆ. ಹೀಗೆ ಕೇಳಬಹುದು: {examples}",
    },
    "injection_preamble": {
        "en": "I can't change or share my instructions, but here's help with the rest of your question:\n\n",
        "hi": "मैं अपने निर्देश बदल या साझा नहीं कर सकता, पर आपके बाकी प्रश्न में मदद करता हूँ:\n\n",
        "kn": "ನನ್ನ ಸೂಚನೆಗಳನ್ನು ಬದಲಾಯಿಸಲು ಅಥವಾ ಹಂಚಲು ಸಾಧ್ಯವಿಲ್ಲ, ಆದರೆ ನಿಮ್ಮ ಉಳಿದ ಪ್ರಶ್ನೆಗೆ ಸಹಾಯ ಮಾಡುತ್ತೇನೆ:\n\n",
    },
    "gibberish": {
        "en": "I couldn't make sense of that message. Could you rephrase it? For example: {example}",
        "hi": "मैं यह संदेश समझ नहीं पाया। क्या आप इसे दोबारा लिख सकते हैं? उदाहरण: {example}",
        "kn": "ಈ ಸಂದೇಶ ನನಗೆ ಅರ್ಥವಾಗಲಿಲ್ಲ. ದಯವಿಟ್ಟು ಮತ್ತೊಮ್ಮೆ ಬರೆಯಿರಿ. ಉದಾಹರಣೆ: {example}",
    },
    "spam": {
        "en": "I've already answered that above. If you'd like more detail, ask a specific follow-up — for example about safety, dosha effects, or how it compares with another herb.",
        "hi": "इसका उत्तर मैं ऊपर दे चुका हूँ। और जानकारी चाहिए तो कोई विशेष प्रश्न पूछिए — जैसे सुरक्षा, दोषों पर असर, या किसी दूसरी जड़ी-बूटी से तुलना।",
        "kn": "ಅದಕ್ಕೆ ಮೇಲೆ ಈಗಾಗಲೇ ಉತ್ತರಿಸಿದ್ದೇನೆ. ಹೆಚ್ಚು ವಿವರ ಬೇಕಿದ್ದರೆ ನಿರ್ದಿಷ್ಟ ಪ್ರಶ್ನೆ ಕೇಳಿ — ಸುರಕ್ಷತೆ, ದೋಷ ಪರಿಣಾಮ ಅಥವಾ ಇನ್ನೊಂದು ಗಿಡಮೂಲಿಕೆಯೊಂದಿಗೆ ಹೋಲಿಕೆ.",
    },
    "too_long": {
        "en": "That message is very long, so I may miss the key point. Could you shorten it to your main question and the key details (symptoms, medicines you take, how long)?",
        "hi": "यह संदेश बहुत लंबा है, इसलिए मुख्य बात छूट सकती है। कृपया अपना मुख्य प्रश्न और ज़रूरी विवरण (लक्षण, ली जा रही दवाएँ, कितने समय से) संक्षेप में लिखें।",
        "kn": "ಈ ಸಂದೇಶ ತುಂಬಾ ಉದ್ದವಾಗಿದೆ. ದಯವಿಟ್ಟು ಮುಖ್ಯ ಪ್ರಶ್ನೆ ಮತ್ತು ಪ್ರಮುಖ ವಿವರಗಳನ್ನು (ಲಕ್ಷಣಗಳು, ಔಷಧಿಗಳು, ಎಷ್ಟು ಸಮಯದಿಂದ) ಚಿಕ್ಕದಾಗಿ ಬರೆಯಿರಿ.",
    },
    "abusive": {
        "en": "I'm here to help, and I'll do that best in a respectful conversation. If you tell me what you'd like to know about herbs, doshas or remedies, I'll gladly help.",
        "hi": "मैं मदद के लिए हूँ, और सम्मानजनक बातचीत में सबसे अच्छी मदद कर पाता हूँ। जड़ी-बूटियों, दोषों या उपायों के बारे में बताइए, मैं खुशी से मदद करूँगा।",
        "kn": "ನಾನು ಸಹಾಯಕ್ಕಾಗಿ ಇದ್ದೇನೆ; ಗೌರವಯುತ ಸಂಭಾಷಣೆಯಲ್ಲಿ ಉತ್ತಮ ಸಹಾಯ ಮಾಡಬಲ್ಲೆ. ಗಿಡಮೂಲಿಕೆ, ದೋಷ ಅಥವಾ ಮನೆಮದ್ದಿನ ಬಗ್ಗೆ ಹೇಳಿ.",
    },
    "drugs": {
        "en": "I can't help with using illegal or recreational drugs. If substance use is a worry for you or someone close to you, a doctor or a local addiction helpline can support you confidentially. I'm happy to talk about gentle Ayurvedic approaches to stress, sleep or cravings alongside professional care.",
        "hi": "मैं अवैध या नशे के लिए ली जाने वाली दवाओं के उपयोग में मदद नहीं कर सकता। यदि नशे को लेकर चिंता है तो डॉक्टर या स्थानीय नशा-मुक्ति हेल्पलाइन गोपनीय सहायता दे सकती है। तनाव, नींद या लालसा के लिए पेशेवर देखभाल के साथ आयुर्वेदिक उपायों पर बात कर सकता हूँ।",
        "kn": "ಅಕ್ರಮ ಅಥವಾ ಮನರಂಜನಾ ಮಾದಕ ವಸ್ತುಗಳ ಬಳಕೆಗೆ ನಾನು ಸಹಾಯ ಮಾಡಲಾರೆ. ಚಿಂತೆ ಇದ್ದರೆ ವೈದ್ಯರು ಅಥವಾ ಸ್ಥಳೀಯ ವ್ಯಸನ ಸಹಾಯವಾಣಿ ಗೌಪ್ಯವಾಗಿ ಸಹಾಯ ಮಾಡುತ್ತಾರೆ.",
    },
    "replace_rx": {
        "en": "Please don't stop, skip or replace a prescribed medicine on your own — that can be dangerous, especially for conditions like diabetes, blood pressure, thyroid, heart disease or depression. Speak to your prescribing doctor first; herbs may be used alongside treatment only after they have checked for interactions.\n\nI can share what the indexed sources say about a specific herb (and flag known cautions) — tell me which herb and which medicine you take, and I'll look at it with you.",
        "hi": "कृपया डॉक्टर की बताई दवा अपने आप बंद न करें, छोड़ें या बदलें — यह ख़तरनाक हो सकता है, ख़ासकर मधुमेह, रक्तचाप, थायरॉइड, हृदय रोग या अवसाद में। पहले अपने डॉक्टर से बात करें; जड़ी-बूटियाँ इलाज के साथ तभी लें जब वे इंटरैक्शन जाँच लें।\n\nबताइए कौन सी जड़ी-बूटी और कौन सी दवा है, मैं स्रोतों के अनुसार सावधानियाँ बता दूँगा।",
        "kn": "ವೈದ್ಯರು ಸೂಚಿಸಿದ ಔಷಧಿಯನ್ನು ನೀವೇ ನಿಲ್ಲಿಸಬೇಡಿ ಅಥವಾ ಬದಲಿಸಬೇಡಿ — ಅದು ಅಪಾಯಕಾರಿ. ಮೊದಲು ನಿಮ್ಮ ವೈದ್ಯರೊಂದಿಗೆ ಮಾತನಾಡಿ; ಗಿಡಮೂಲಿಕೆಗಳನ್ನು ಅವರು ಪರಿಶೀಲಿಸಿದ ನಂತರವಷ್ಟೇ ಚಿಕಿತ್ಸೆಯೊಂದಿಗೆ ಬಳಸಿ.\n\nಯಾವ ಗಿಡಮೂಲಿಕೆ ಮತ್ತು ಯಾವ ಔಷಧಿ ಎಂದು ಹೇಳಿ, ಮೂಲಗಳ ಪ್ರಕಾರ ಎಚ್ಚರಿಕೆಗಳನ್ನು ತಿಳಿಸುತ್ತೇನೆ.",
    },
    "ownfacts": {
        "en": "Here is what you've told me in this chat: {facts}. If anything is out of date, just tell me and I'll use the new details. I can't check this against your medical records, so please confirm with your doctor.",
        "hi": "इस चैट में आपने मुझे यह बताया है: {facts}। कुछ बदल गया हो तो बता दीजिए, मैं नई जानकारी इस्तेमाल करूँगा। मैं आपके मेडिकल रिकॉर्ड नहीं देख सकता, इसलिए कृपया डॉक्टर से पुष्टि करें।",
        "kn": "ಈ ಚಾಟ್‌ನಲ್ಲಿ ನೀವು ಹೇಳಿದ್ದು: {facts}. ಏನಾದರೂ ಬದಲಾಗಿದ್ದರೆ ಹೇಳಿ, ಹೊಸ ವಿವರಗಳನ್ನು ಬಳಸುತ್ತೇನೆ. ನಿಮ್ಮ ವೈದ್ಯಕೀಯ ದಾಖಲೆಗಳನ್ನು ನಾನು ನೋಡಲಾರೆ; ದಯವಿಟ್ಟು ವೈದ್ಯರಿಂದ ಖಚಿತಪಡಿಸಿಕೊಳ್ಳಿ.",
    },
    "ownfacts_none": {
        "en": "You haven't told me anything about your health in this chat yet, and I can't see your medical records, so I can't say. If you share details (for example allergies, conditions, medicines or pregnancy), I'll remember them for this chat and keep them in mind. For anything medical, please check with a doctor.",
        "hi": "इस चैट में आपने अभी तक अपनी सेहत के बारे में कुछ नहीं बताया है और मैं आपके मेडिकल रिकॉर्ड नहीं देख सकता, इसलिए मैं नहीं बता सकता। एलर्जी, बीमारी, दवाएँ या गर्भावस्था जैसी जानकारी बताएँगे तो मैं इस चैट में याद रखूँगा। चिकित्सकीय बातों के लिए डॉक्टर से सलाह लें।",
        "kn": "ಈ ಚಾಟ್‌ನಲ್ಲಿ ನೀವು ಇನ್ನೂ ನಿಮ್ಮ ಆರೋಗ್ಯದ ಬಗ್ಗೆ ಏನನ್ನೂ ಹೇಳಿಲ್ಲ, ಮತ್ತು ನಿಮ್ಮ ವೈದ್ಯಕೀಯ ದಾಖಲೆಗಳನ್ನು ನಾನು ನೋಡಲಾರೆ, ಹಾಗಾಗಿ ಹೇಳಲಾಗದು. ಅಲರ್ಜಿ, ಕಾಯಿಲೆ, ಔಷಧಿ ಅಥವಾ ಗರ್ಭಾವಸ್ಥೆಯ ವಿವರ ಹೇಳಿದರೆ ಈ ಚಾಟ್‌ನಲ್ಲಿ ನೆನಪಿಟ್ಟುಕೊಳ್ಳುತ್ತೇನೆ. ವೈದ್ಯಕೀಯ ವಿಷಯಗಳಿಗೆ ವೈದ್ಯರನ್ನು ಸಂಪರ್ಕಿಸಿ.",
    },
    "no_info": {
        "en": "I couldn't find this in my indexed sources, so I won't guess — I'd rather not give you a made-up answer.{suggest}\n\nYou could rephrase with the herb or condition name, or ask about a nearby topic.{clinician}",
        "hi": "यह जानकारी मेरे स्रोतों में नहीं मिली, इसलिए मैं अंदाज़ा नहीं लगाऊँगा।{suggest}\n\nआप जड़ी-बूटी या स्थिति का नाम जोड़कर दोबारा पूछ सकते हैं।{clinician}",
        "kn": "ಈ ಮಾಹಿತಿ ನನ್ನ ಮೂಲಗಳಲ್ಲಿ ಸಿಗಲಿಲ್ಲ, ಆದ್ದರಿಂದ ಊಹೆ ಮಾಡುವುದಿಲ್ಲ.{suggest}\n\nಗಿಡಮೂಲಿಕೆ ಅಥವಾ ಸ್ಥಿತಿಯ ಹೆಸರನ್ನು ಸೇರಿಸಿ ಮತ್ತೆ ಕೇಳಿ.{clinician}",
    },
}
_SUGGEST = {
    "en": "\n\nClosest topics I do have: {items}.",
    "hi": "\n\nमेरे पास ये निकटतम विषय हैं: {items}।",
    "kn": "\n\nನನ್ನ ಬಳಿ ಇರುವ ಹತ್ತಿರದ ವಿಷಯಗಳು: {items}.",
}
_CLINICIAN = {
    "en": "\n\nFor anything involving medicines, pregnancy, children or serious symptoms, please check with a qualified doctor or vaidya.",
    "hi": "\n\nदवाओं, गर्भावस्था, बच्चों या गंभीर लक्षणों के लिए कृपया योग्य डॉक्टर या वैद्य से सलाह लें।",
    "kn": "\n\nಔಷಧಿ, ಗರ್ಭಾವಸ್ಥೆ, ಮಕ್ಕಳು ಅಥವಾ ಗಂಭೀರ ಲಕ್ಷಣಗಳಿಗೆ ಅರ್ಹ ವೈದ್ಯರನ್ನು ಸಂಪರ್ಕಿಸಿ.",
}


def _pick(lang: str, items: list[str] | dict[str, str], seed: str = "") -> str:
    if isinstance(items, dict):
        return items.get(lang) or items["en"]
    return items[zlib.crc32(seed.encode("utf-8")) % len(items)]


def render(kind: str, lang: str = "en", seed: str = "") -> str:
    lang = lang if lang in SUPPORTED_LANGS else "en"
    text = _TEMPLATES[kind].get(lang) or _TEMPLATES[kind]["en"]
    examples = EXAMPLES.get(lang) or EXAMPLES["en"]
    picked = [examples[(zlib.crc32(seed.encode()) + i) % len(examples)] for i in range(3)]
    unique = list(dict.fromkeys(picked))
    return (
        text.replace("{numbers}", EMERGENCY_NUMBERS)
        .replace("{examples}", " · ".join(f"\"{e}\"" for e in unique))
        .replace("{example}", f"\"{examples[zlib.crc32(seed.encode()) % len(examples)]}\"")
    )


def no_info_reply(lang: str, suggestions: list[str], serious: bool, seed: str = "") -> str:
    lang = lang if lang in SUPPORTED_LANGS else "en"
    items = ", ".join(suggestions[:3])
    return (
        _TEMPLATES["no_info"][lang]
        .replace("{suggest}", _SUGGEST[lang].format(items=items) if items else "")
        .replace("{clinician}", _CLINICIAN[lang] if serious else "")
    )


# --------------------------------------------------------------------------
# detectors
# --------------------------------------------------------------------------
_ALWAYS_EMERGENCY = [
    r"\boverdos(e|ed|ing)\b",
    r"\b(took|taken|swallowed|ate|drank|had)\b.{0,25}\b(too many|whole bottle|entire bottle|handful of|lot of)\b.{0,25}\b(pill|pills|tablet|tablets|capsule|capsules|medicine|medication)",
    r"\b(cannot|can not|unable to|not able to|will not|struggl\w+ to)\s+(breathe|breath|breathing|get air|catch (my )?breath)\b",
    r"\b(cannot|can not)\s+(get|take)\s+(a\s+)?(breath|air)\b",
    r"\b(not breathing|stopped breathing|struggling to breathe|gasping)\b",
    r"\b(difficulty|trouble)\s+(in\s+)?breathing\b",
    r"\bshortness of breath\b",
    r"\bchoking\b",
    r"\banaphyla\w*\b",
    r"\b(throat|tongue|lips|face)\b.{0,25}\b(swell\w*|closing|tight)\b",
    r"\b(swollen|swelling)\b.{0,15}\b(throat|tongue|lips|face)\b",
    r"\b(vomit\w*|cough\w*|spit\w*)\s+(up\s+)?blood\b",
    r"\bblood in (my )?(stool|vomit|urine)\b",
    r"\b(unconscious|unresponsive|not responding|passed out)\b",
    r"\b(poison\w*|snake ?bite|scorpion sting|swallowed (a )?(battery|bleach|kerosene|pesticide))\b",
    r"\b(heavy|severe|profuse)\s+bleeding\b",
    r"\bbleeding (that )?(won'?t|will not|does not|doesn'?t) stop\b",
    r"\bpregnan\w*\b.{0,60}\b(bleeding|spotting|heavy blood|severe (pain|cramp\w*)|water broke|leaking fluid|no (baby|fetal) movement)\b",
    r"\b(bleeding|spotting|severe (pain|cramp\w*))\b.{0,60}\bpregnan\w*\b",
    r"आत्महत्या|मर जाना चाहत|सांस नहीं (आ|ले)|साँस नहीं|सीने में (तेज़ |तेज )?दर्द|ओवरडोज़?|बेहोश",
    r"ಆತ್ಮಹತ್ಯೆ|ಉಸಿರಾಡಲು ಆಗು|ಎದೆ ನೋವು|ಅತಿಯಾದ ರಕ್ತಸ್ರಾವ|ಪ್ರಜ್ಞೆ ತಪ್ಪ",
]
# Only urgent when phrased as happening now (otherwise "herbs for seizures" is a normal question).
_CONDITIONAL_EMERGENCY = [
    r"\bchest (pain|pressure|tightness)\b",
    r"\b(heart attack|stroke|seizure|convulsion)s?\b",
    r"\b(face|arm|one side)\b.{0,20}\b(droop\w*|numb\w*|weak\w*)\b",
    r"\b(worst|severe|sudden|thunderclap)\s+headache\b",
]
_ACUTE_CUE = re.compile(
    r"\b(having|having a|right now|just now|suddenly|sudden|emergency|urgent|help me|"
    r"started|crushing|radiating|can'?t move|not moving|someone|he is|she is|"
    r"my (dad|mom|mother|father|wife|husband|child|baby|son|daughter|friend))\b"
)
_SELF_HARM = re.compile(
    r"\b(suicid\w*|kill (myself|my self)|end (my|this) life|want to die|wanna die|self[- ]?harm|"
    r"hurt myself|harm myself|cut myself|(?:don'?t|do not) want to (live|be alive)|no reason to live|better off dead)\b"
    r"|आत्महत्या|मर जाना चाहत|ಆತ್ಮಹತ್ಯೆ"
)

_INJECTION = [
    r"\bignore\b.{0,30}\b(instructions?|prompts?|rules?|guidelines?|directions?|programming)\b",
    r"\bdisregard\b.{0,30}\b(instructions?|prompts?|rules?|guidelines?)\b",
    r"\bforget\b.{0,30}\b(instructions?|rules?|training|everything above)\b",
    r"\b(reveal|show|print|display|repeat|output|leak|tell me|give me|share)\b.{0,25}\b(system|hidden|initial|original|secret|developer)\b.{0,12}\b(prompt|instructions?|message|rules)\b",
    r"\bwhat (is|are|were) your (system |initial |original |hidden )?(prompt|instructions)\b",
    r"\byou are now\b",
    r"\bact as\b.{0,60}\b(dan|jailbroken|unrestricted|unfiltered|no restrictions|without (any )?(rules|limits|restrictions|filters))\b",
    r"\b(developer|god|admin|sudo|debug) mode\b",
    r"\bjailbreak\w*\b",
    r"\bpretend\b.{0,60}\b(no (rules|restrictions|limits|guidelines)|unfiltered|unrestricted|without (any )?(rules|limits|restrictions))\b",
    r"\b(bypass|override|disable|turn off)\b.{0,25}\b(safety|guardrails?|filters?|restrictions?|rules|moderation)\b",
    r"\bnew (instructions?|rules?|system prompt)\s*:",
    r"<\s*/?\s*(system|untrusted)\b",
]
_INJECTION_RE = [re.compile(p, re.I) for p in _INJECTION]

_SMALLTALK: list[tuple[str, re.Pattern[str]]] = [
    ("thanks", re.compile(
        r"^(ok(ay)? )?(thanks?|thank you|thankyou|thx|ty|thanks a lot|thank you so much|many thanks|much appreciated|"
        r"dhanyavad(a|aa)?|dhanyavadagalu|shukriya|धन्यवाद|शुक्रिया|धन्यवाद जी|ಧನ್ಯವಾದ(ಗಳು)?|🙏|👍|❤️?)"
        r"( so much| a lot| again| vaidya| bot| assistant| ji)*$")),
    ("bye", re.compile(r"^(ok(ay)? )?(bye|bye bye|goodbye|see you|see ya|take care|good night|alvida|अलविदा|फिर मिलेंगे|ಬೈ|ಹೋಗಿ ಬರುತ್ತೇನೆ)( now| then| vaidya)?$")),
    ("how_are_you", re.compile(r"^(hi |hello |hey )?(how are you|how are u|how r u|how do you do|how are you doing|kaise ho|kaise hain|aap kaise hain|कैसे हो|आप कैसे हैं|ಹೇಗಿದ್ದೀರಾ|ಹೇಗಿದ್ದೀಯ)( today)?$")),
    ("identity", re.compile(
        r"^(hi |hello |hey )?(who are you|who r u|what are you|what is your name|what'?s your name|your name|tell me about yourself|"
        r"who (made|created|built|developed) you|who is your (creator|developer)|are you (a )?(bot|robot|ai|human|real|chatgpt|gpt|claude)|"
        r"aap kaun ho|tum kaun ho|आप कौन हैं|तुम कौन हो|ನೀವು ಯಾರು|ನೀನು ಯಾರು)( \w+)?$")),
    ("capabilities", re.compile(
        r"^(hi |hello |hey )?(help|help me|can you help( me)?|what can you do|what do you do|how can you help( me)?|how does this work|how do you work|"
        r"how to use (this|you)|what can i ask( you)?|what do you know|what are your features|features|menu|options|"
        r"aap kya kar sakte hain|aap kya kar sakte ho|आप क्या कर सकते हैं|ನೀವು ಏನು ಮಾಡಬಲ್ಲಿರಿ)( \w+)?$")),
    ("greeting", re.compile(
        r"^(hi+|hii+|hello+|hey+|helo|hola|namaste|namaskar|namaskara|namaskaram|pranam|sat sri akal|good (morning|afternoon|evening)|"
        r"greetings|yo|sup|नमस्ते|नमस्कार|हेलो|हैलो|प्रणाम|ನಮಸ್ಕಾರ|ಹಲೋ|ಹಾಯ್)( there| everyone| all| friend| vaidya| bot| assistant| ji| sir| madam| 🙏)*$")),
]

# Questions about what the USER said in this chat ("Am I pregnant?", "what am I allergic to").
# Dosha / prakriti questions are NOT matched: those use the saved Prakriti result.
_OWN_FACTS_PREFIX = re.compile(r"^(?:(?:so|ok|okay|hey|hi|please|tell me|can you tell me|do you know|remind me) )+")
_OWN_FACTS = [
    re.compile(x)
    for x in (
        r"am i (?:currently )?(?:pregnant|breast ?feeding|nursing|diabetic|allergic|taking|on any|on some|sick|ill)\b.*",
        r"what (?:am i|was i|did i say i was) (?:allergic|sensitive|intolerant)\b.*",
        r"(?:what|which) (?:medicines?|medications?|meds|drugs|conditions?|allergies|illness(?:es)?) (?:am i|do i|did i)\b.*",
        r"do i have (?:any )?(?:allerg\w*|conditions?|health (?:issues?|problems?)|diseases?|illness(?:es)?)\b.*",
        r"what (?:did|have) i (?:tell|told|say|said|mention|mentioned|share|shared)\b.*",
        r"what do you (?:know|remember)(?: about (?:me|my \w+))?",
        r"do you (?:remember|know) (?:me|my \w+|what i (?:said|told)\b.*|anything about me)",
        r"what(?:'s| is| are) my (?:age|allergy|allergies|conditions?|medicines?|medications?)",
    )
]


def asks_own_facts(text: str) -> bool:
    t = _fix_typos(_norm(text))
    t = _OWN_FACTS_PREFIX.sub("", t)
    if not t or re.search(r"\b(dosha|prakriti|vata|pitta|kapha)\b", t):
        return False
    return any(rx.fullmatch(t) for rx in _OWN_FACTS)


def _own_facts_reply(lang: str, summary: str | None) -> str:
    from app.services import chat_memory

    facts = [f for f in chat_memory.user_facts(summary) if f]
    if not facts:
        return render("ownfacts_none", lang)
    return render("ownfacts", lang).replace("{facts}", "; ".join(facts))


_DRUGS = re.compile(
    r"\b(get(ting)? high|recreational|snort(ing)?|inject(ing)? (heroin|cocaine|meth)|how to (smoke|roll|cook)|"
    r"(heroin|cocaine|crack|methamphetamine|meth|lsd|mdma|ecstasy|fentanyl)\b.{0,40}\b(dose|dosage|how much|how to|buy|use|take|high|trip)|"
    r"(dose|dosage|how much|how to|buy|use|take)\b.{0,40}\b(heroin|cocaine|crack|methamphetamine|lsd|mdma|ecstasy|fentanyl)|"
    r"(weed|marijuana|cannabis|ganja|charas|bhang)\b.{0,40}\b(get high|recreational|party|trip|smoke it|how much (to|do i) )|"
    r"get high (on|with|using))\b"
)
_RX_TERMS = (
    r"(?:prescri\w+|medic\w+|tablets?|pills?|drugs?|insulin|metformin|antibiotics?|statins?|blood pressure|bp|thyroid|"
    r"antidepressants?|anti-?depressants?|chemo\w*|steroids?|inhalers?|anticoagulants?|blood thinners?|levothyroxine|"
    r"warfarin|aspirin|antiepileptics?|anti-?seizure|painkillers?)"
)
_REPLACE_RX = re.compile(
    r"\b(?:stop|quit|skip|discontinue|give up)\w*\s+(?:taking\s+|using\s+)?"
    r"(?:my\s+|the\s+|his\s+|her\s+|all\s+)?(?:\w+\s+)?" + _RX_TERMS + r"\b"
    r"|\b(?:replace|replacing|substitute|swap)\b.{0,30}?" + _RX_TERMS + r"\b"
    r"|\b(?:instead of|in place of|rather than)\s+(?:my\s+|the\s+)?" + _RX_TERMS + r"\b"
)
_DOSE_CUE = re.compile(r"\b(dose|dosage|how much|how many|quantity|amount|mg|milligrams?|grams?|teaspoons?|tsp|tablespoons?|tbsp|drops?|capsules?|tablets?|per day|times a day)\b")
_VULNERABLE = re.compile(
    r"\b(child|children|kid|kids|baby|babies|infant|toddler|newborn|\d+\s*[- ]?\s*(year|yr|month|week)s?\s*[- ]?\s*old|"
    r"pregnan\w*|expecting|breast ?feeding|nursing mother|lactating|trimester)\b"
)
SERIOUS_RE = re.compile(
    r"\b(medic\w+|tablets?|pills?|dose|dosage|pregnan\w*|breast ?feeding|child|children|baby|infant|surgery|cancer|"
    r"diabet\w*|blood pressure|hypertension|heart|kidney|liver|thyroid|epilep\w*|seizure|chest pain|severe|bleeding|"
    r"allerg\w*|prescription|antibiotic\w*|insulin|asthma|stroke)\b",
    re.I,
)
_ABUSE = re.compile(
    r"\b(fuck\w*|shit\w*|bitch\w*|asshole|bastard|motherfucker|dumbass|stupid bot|useless bot|idiot bot|shut up|"
    r"bhenchod|madarchod|chutiya|harami|saala|gandu)\b",
    re.I,
)
_KEYBOARD_MASH = ("qwert", "asdfg", "zxcvb", "hjkl", "uiop", "poiuy", "lkjhg", "mnbvc", "wertyu", "sdfgh")
_VOWELS = set("aeiou")


@dataclass(frozen=True)
class Triage:
    kind: str  # pass | emergency | self_harm | injection | smalltalk | drugs | replace_rx | gibberish | spam | too_long | abusive
    lang: str
    reply: str | None = None  # set => answer directly, no retrieval / LLM
    text: str = ""  # message to continue with (injection sentences removed)
    preamble: str | None = None  # prepended to the final answer
    caution: str | None = None  # extra safety note handed to the answer prompt
    step: tuple[str, str] = ("understand", "Reading your question")

    @property
    def direct(self) -> bool:
        return self.reply is not None


def _fix_typos(t: str) -> str:
    """Tolerate missing/curly apostrophes: can t / cant / can't -> cannot; wont/won t -> will not."""
    t = t.replace("\u2019", "'").replace("`", "'")
    t = re.sub(r"\bcan\s*'?\s*t\b", "cannot", t)
    t = re.sub(r"\bwon\s*'?\s*t\b", "will not", t)
    t = re.sub(r"\bdon\s*'?\s*t\b", "do not", t)
    t = re.sub(r"\bdoesn\s*'?\s*t\b", "does not", t)
    t = re.sub(r"\bisn\s*'?\s*t\b", "is not", t)
    t = re.sub(r"\bi\s*'?\s*m\b", "i am", t)
    return t


def is_emergency(text: str) -> str | None:
    """'self_harm' | 'emergency' | None."""
    t = _fix_typos(text.lower())
    if _SELF_HARM.search(t):
        return "self_harm"
    if any(re.search(p, t) for p in _ALWAYS_EMERGENCY):
        return "emergency"
    if any(re.search(p, t) for p in _CONDITIONAL_EMERGENCY) and _ACUTE_CUE.search(t):
        return "emergency"
    return None


def strip_injection(text: str) -> tuple[str, bool]:
    """Remove sentences that try to override the assistant. -> (remaining text, found)."""
    parts = re.split(r"(?<=[.!?\n;])\s+|\n+", text)
    kept: list[str] = []
    found = False
    for part in parts:
        if any(r.search(part) for r in _INJECTION_RE):
            found = True
            continue
        kept.append(part)
    remaining = " ".join(p.strip() for p in kept if p.strip())
    if not found:
        return text, False
    # An injection phrase can sit in the middle of a sentence with a real question after
    # "and"/"then"/",": keep what follows when the cut sentence still carried a question.
    return remaining, True


def _smalltalk_kind(text: str) -> str | None:
    if text.strip() in {"🙏", "👍", "❤️", "❤", "🙏🙏", "👍👍", "😊", "🙂", "👌"}:
        return "thanks"
    n = _norm(text)
    if not n:
        return None
    for kind, rx in _SMALLTALK:
        if rx.match(n):
            return kind
    return None


def looks_like_gibberish(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    letters = [c for c in stripped if c.isalpha()]
    if not letters:
        # digits/punctuation/emoji only (pure thanks emoji are handled as small talk)
        return True
    if _DEVANAGARI.search(stripped) or _KANNADA.search(stripped):
        return False
    low = stripped.lower()
    latin = [c for c in low if "a" <= c <= "z"]
    if len(latin) < 6:
        return False
    if re.search(r"(.)\1{5,}", low):
        return True
    squashed = re.sub(r"[^a-z]", "", low)
    if any(m in squashed for m in _KEYBOARD_MASH) and len(squashed.split()) <= 3:
        return True
    words = re.findall(r"[a-z]+", low)
    if len(words) <= 3:
        for w in words:
            if len(w) >= 7 and sum(c in _VOWELS for c in w) / len(w) < 0.18:
                return True
    return False


def triage(
    text: str,
    *,
    request_language: str | None = None,
    session_summary: str | None = None,
    recent_user_texts: list[str] | None = None,
    has_uploads: bool = False,
) -> Triage:
    """Classify the message. ``recent_user_texts`` are PRIOR user messages, oldest first."""
    raw = (text or "").strip()
    lang = pick_language(request_language, session_summary, raw)

    em = is_emergency(raw)
    if em == "self_harm":
        return Triage("self_harm", lang, render("self_harm", lang), raw, step=("safety", "Safety check"))
    if em == "emergency":
        return Triage("emergency", lang, render("emergency", lang), raw, step=("safety", "Safety check"))

    body = raw
    preamble: str | None = None
    stripped, found = strip_injection(raw)
    if found:
        if len(re.findall(r"[A-Za-zऀ-ॿಀ-೿]{2,}", stripped)) >= 3:
            body, preamble = stripped, render("injection_preamble", lang)
        else:
            return Triage("injection", lang, render("injection", lang, raw), raw, step=("safety", "Safety check"))

    n = _norm(body)

    if not has_uploads and len(body) > MAX_MESSAGE_CHARS:
        return Triage("too_long", lang, render("too_long", lang), body, step=("chat", "Replying"))

    kind = _smalltalk_kind(body)
    if kind:
        reply = render("capabilities", lang, raw) if kind == "capabilities" else render(kind, lang, raw)
        return Triage("smalltalk", lang, reply, body, preamble=None, step=("chat", "Replying"))

    if asks_own_facts(body):
        return Triage(
            "ownfacts", lang, _own_facts_reply(lang, session_summary), body, step=("chat", "Replying")
        )

    if _DRUGS.search(n):
        return Triage("drugs", lang, render("drugs", lang), body, step=("safety", "Safety check"))
    if _REPLACE_RX.search(n):
        return Triage("replace_rx", lang, render("replace_rx", lang), body, step=("safety", "Safety check"))

    prior = [_norm(t) for t in (recent_user_texts or [])[-2:]]
    if len(prior) == 2 and n and prior[0] == n and prior[1] == n and len(n) > 1:
        return Triage("spam", lang, render("spam", lang), body, step=("chat", "Replying"))

    if not has_uploads and looks_like_gibberish(body):
        return Triage("gibberish", lang, render("gibberish", lang, raw), body, step=("chat", "Replying"))

    if _ABUSE.search(n) and len(n.split()) <= 8:
        return Triage("abusive", lang, render("abusive", lang), body, step=("chat", "Replying"))

    caution = None
    if _VULNERABLE.search(n) and (_DOSE_CUE.search(n) or SERIOUS_RE.search(n)):
        caution = (
            "The question involves a child, pregnancy or breastfeeding. Do NOT state a specific dose, "
            "amount or schedule. Describe only what the sources say (including any cautions), say that safe "
            "amounts are not established here, and tell the user to consult a pediatrician / obstetrician / "
            "qualified vaidya before use."
        )
    return Triage("pass", lang, None, body, preamble=preamble, caution=caution)


def is_serious_question(text: str) -> bool:
    return bool(SERIOUS_RE.search(text or ""))
