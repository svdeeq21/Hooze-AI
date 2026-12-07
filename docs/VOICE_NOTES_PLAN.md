# Voice notes and Nigerian languages: plan

Status: **plan only, nothing here is built.** Written 7 December 2026. Today voice notes work in English only. This document says
where that stands, what "understanding Hausa, Yoruba, Igbo and Pidgin" really takes, the options, and the order to do it in.

## 1. Where it stands today (from the code)

- **The path.** The WhatsApp bridge marks a voice note as `audio` (`hooze/channels/evolution.py`). The pipeline downloads it through the
  channel adapter, then hands it to the transcriber (`hooze/runtime/pipeline.py`, "voice notes -> transcript"). The resulting text goes
  through exactly the same steps as a typed message: the hand-off gate, the property search, the assistant.
- **The transcriber** is `hooze/llm/transcription.py`, Groq's hosted `whisper-large-v3-turbo`. It needs `GROQ_API_KEY`; without the key
  every voice note gets the "could you type that?" reply.
- **English only, on purpose.** Whisper reports the language it heard, and anything other than English is rejected. The reason is in
  the file: on Hausa or Yoruba, Whisper produces confident nonsense, and a confident wrong transcript is worse than asking the customer
  to type. Known Whisper "hallucinations" on silence ("thanks for watching") are rejected too.
- **On any failure** (no key, an error, a timeout after 30 s, another language, silence) the customer gets *"I caught your voice note but
  couldn't make it out — could you type that for me?"* (`DEFAULT_MEDIA_REPLIES["audio"]`).
- **Pidgin** is not a language Whisper reports, so a Pidgin note usually comes back labelled English and is accepted. How well it is
  transcribed has never been measured.

Gaps this leaves:

1. **No record of failures.** A voice note that wasn't understood leaves no event, so nobody can say how many customers sent Hausa
   notes and were asked to type.
2. **Staff can't tell it was a voice note.** A transcribed note is stored as an ordinary text message, so the team reading the chat
   doesn't know the words came from a transcription, which may be wrong.
3. **The audio isn't kept** (good for privacy), but that also means a doubtful transcript can't be checked later.

## 2. What "understanding other languages" takes: three separate problems

| problem | today | what it needs |
|---|---|---|
| **Hearing**: speech to text | English (and Pidgin, roughly) | a speech model that is good at Hausa, Yoruba, Igbo and Pidgin, including code-switching ("I wan buy land for Kuje, miliyan hamsin") |
| **Understanding**: text to "land, Kuje, ₦50m" | the property search reads English words and numbers | either the search learns each language's words for land, rent, bedrooms, million..., or the transcript is translated to English first |
| **Replying** in the customer's language | the assistant replies in the language the agency set (`identity.languages`, English by default) | a decision per agency: reply in the customer's language, or in English while saying it understood |

The middle problem is the one most plans miss. The property search (`hooze/capabilities/listings.py`) is deliberately rule-based so that
budgets and areas are never guessed. It understands "50 million", "50m" and "₦50,000,000", but not "miliyan hamsin". The safe design is
for the transcriber to return **the original words plus an English version**. The search reads the English, the team sees both, and
the assistant gets both, so it can answer in the customer's language where the agency allows it.

## 3. Options for the hearing part

Checked on 7 December 2026 from public pages; **check prices, terms and language lists directly with each provider before choosing**,
because this market is moving fast.

| option | languages (as stated by the source) | for | against |
|---|---|---|---|
| **Keep Groq Whisper, allow more languages** | Whisper lists Hausa and Yoruba | no new vendor; one setting | the very quality problem that made us reject them; Igbo and Pidgin not covered |
| **Gemini transcription** ([Gemini 3.5 Transcribe](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-transcribe)) | 85+ locales with language detection; Hausa listed as *Experimental*; Yoruba and Igbo not confirmed in what I saw | same vendor as the AI model already in use, and a multimodal model can transcribe **and** translate in one call | Hausa is experimental; check the full language table |
| **Intron Sahara** ([TechCabal, Mar 2026](https://techcabal.com/2026/03/05/intron-expands-sahara-to-57-languages/)) | 57 languages, including Hausa, Yoruba, Igbo and Pidgin | Nigerian company built for African accents and languages | a new vendor and contract; pricing not public in what I saw |
| **N-ATLaS** (NCAIR and Awarri; [TechCabal, Sep 2025](https://techcabal.com/2025/09/25/nigerian-government-awarri-launch-n-atlas/), [Hugging Face](https://huggingface.co/NCAIR1/N-ATLaS)) | speech models for Yoruba, Hausa, Igbo, Nigerian English and Pidgin | Nigerian, open | self-hosted (GPUs); free for prototypes, but products beyond 1,000 users need a formal arrangement |
| **NaijaVox-V1** ([model card](https://huggingface.co/Axiveri/NaijaVox-V1)) | open weights; self-reported error rates of 17% Pidgin, 29% Yoruba, 31% Hausa, 42% Igbo (small 50-sample tests) | open, measurable | self-hosted; a 30–40% word error rate is too high for budgets and area names without a confirm-back |
| Others: [AssemblyAI](https://www.assemblyai.com/languages/hausa) (Hausa, Yoruba pages), ElevenLabs Scribe (Hausa), [Gladia](https://www.gladia.io/product/languages/yoruba) (Yoruba, says it handles code-switching) | partial | hosted APIs | partial coverage of the four |

**Recommendation for "start small":** a hosted API, not self-hosting. Run a bake-off (phase 2) between **Gemini** (no new vendor) and
**Intron** (built for these languages). Choose per language from measured results, not from vendor pages. Self-hosting (N-ATLaS,
NaijaVox) only makes sense once volume or cost justifies running GPUs.

## 4. The plan, in order

### Phase 0: measure (small, no new vendor, do first)

- Log a `VOICE_NOTE_NOT_UNDERSTOOD` event with the reason (no key / other language / silence / error), the language Whisper heard, and
  the note's length. Never the audio or the words.
- Mark transcribed messages in the chat, so the team sees "🎤 voice note, transcribed" next to the text.
- A dashboard count: voice notes per agency per week, understood vs not, by language heard.
- Change the fallback reply to say what works today, e.g. *"I can understand voice notes in English for now. Could you type it, or
  send it in English?"* Agencies can edit this message.

This tells us how many customers actually send Hausa, Yoruba, Igbo or Pidgin notes before anyone pays for anything.

### Phase 1: make the transcriber pluggable

- Change the transcriber's answer from "text or nothing" to `{text, english, language, confidence}`.
- Add a **chain**: Whisper first (cheap, fast, good at English). If the language it hears is one an agency has switched on, send the
  same audio to the chosen provider for that language. Nothing else changes in the pipeline: the English version enters the search,
  and the original is stored and shown to the team.
- A per-agency setting: which voice-note languages to accept (off by default), and whether to reply in that language or in English.
- Keep the 30-second limit and the "please type" fallback on any failure. At hundreds of customers at once, cap concurrent transcriptions
  per provider so one slow provider can't hold up text messages.

### Phase 2: bake-off on real speech

- Build a test set of **property requests read aloud** by native speakers of each language, 50–100 per language. Cover budgets in
  words, area names, bedrooms, and code-switching. Collect them with consent, and keep them out of the public repository.
- Score each provider on two things:
  - **word error rate**;
  - **slot accuracy**, which matters more: did area, kind, budget and bedrooms come out right? The simulation in
    `scripts/simulate_leads.py` already scores exactly this for typed messages, and can be pointed at transcripts.
- Pick per language. Re-run the bake-off whenever a provider changes models.

### Phase 3: confirm before acting on a doubtful note

- When confidence is low, or the note contains a number, repeat it back before searching: *"Just to be sure: land in Kuje, up to ₦50
  million?"* One extra message is cheaper than showing the wrong properties or booking the wrong day.
- Never take a booking or a payment-related step from a voice note without that confirmation.

### Phase 4: replying in the customer's language (optional, per agency)

- Only for languages the agency switched on. The assistant gets the original words and the English version, and answers in the
  customer's language. Prices, areas and listing facts still come only from the records, exactly as today.
- Have native speakers review a sample of replies per language before switching it on for customers.

## 5. Privacy and cost

- A voice is personal data under Nigeria's Data Protection Act 2023. The audio goes only to the chosen speech provider, under a data
  processing agreement, and is never stored by Hooze (as today). The privacy notice (`docs/PRIVACY_NOTICE_DRAFT.md`) must name the
  speech provider before phase 1 goes live.
- Voice notes are short (typically 5–30 seconds). Providers charge per minute of audio, so the phase 0 counts give the monthly cost
  before anything is switched on.

## 6. Decisions that are yours

1. Which languages first? Abuja agencies probably need Hausa and Pidgin first, Lagos agencies Yoruba and Pidgin. Phase 0 will show it.
2. Reply in the customer's language, or understand it and reply in English?
3. The provider for the bake-off: Gemini, Intron, or both.
