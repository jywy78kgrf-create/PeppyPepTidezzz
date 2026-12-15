# Progression Box

**Styles:** Motown (Funk Brothers piano, backbeat guitar, 12/8 ballad, Jamerson-style bass), Stax (Cropper double-stops, Booker T. organ, Memphis Horns, Dunn-style bass), Gospel (rootless upper structures, grace slides, approach chords, walk-ups, church runs), plus generic patterns. See [STYLE_NOTES.md](STYLE_NOTES.md) for what each one models and what's missing.

Classic chord progressions (contemporary pop, 60s soul/Motown/Stax, doo-wop, gospel, neo-soul, blues, jazz moves) → MIDI for Pro Tools.

Single file, no install: open `index.html` in **Chrome or Edge** (Safari has no Web MIDI).

## Two ways into Pro Tools

**1. Export .mid (works everywhere)**
Pick progression, key, tempo, pattern → **Export .mid** → drag into the Pro Tools timeline (or File ▸ Import ▸ MIDI). File is Type 1: tempo/markers track, `Chords` track, `Bass` track. Chord names import as markers.

**2. Live MIDI (Mac, IAC Driver)**
1. Audio MIDI Setup ▸ Window ▸ Show MIDI Studio ▸ IAC Driver ▸ check *Device is online*. Add a second bus if you want clock sync.
2. In Progression Box, set **Output port** = IAC Bus 1. Chords default to ch 1, bass to ch 2.
3. In Pro Tools, create an Instrument track (your piano/organ/Rhodes VI), input = *IAC Bus 1 – channel 1*, record-arm it. Add a second Instrument track on channel 2 for bass.
4. Press Play (or the spacebar) in Progression Box. Record in Pro Tools to capture it.

**Locking to the Pro Tools transport:** Setup ▸ MIDI ▸ MIDI Beat Clock → enable it and send it to IAC Bus 2. In Progression Box set **Sync to clock from** = IAC Bus 2. Playback then follows Pro Tools Start/Stop/Song Position. (Not yet tested against a real Pro Tools session.)

Windows: use loopMIDI to create the virtual ports.

## Numeral syntax
`I vi IV V` · minor keys relative to the tonic: `i bVI bIII bVII` · length: `V7:2` (beats, default 4) ·
types: `7 maj7 6 9 maj9 add9 6/9 11 13 sus4 sus2 7sus4 7#9 7b9 7#5 maj7#11 ° °7 ø7 +` · uppercase = major, lowercase = minor (`ii7` = m7, `II7` = dominant).
