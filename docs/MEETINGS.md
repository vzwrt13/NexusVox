# Meeting capture

NexusVox can record a meeting or call without a bot in it: it captures your microphone and the
system audio (what the other participants say) on your PC, transcribes both and gives you one
transcript with numbered speakers, like an upload with speaker detection. Everything stays on your machine; the audio goes only to the
transcription model you have configured (see the Requirements in the README).

Dictation keeps working while a meeting is recorded. The microphone also records what you dictate, so the
meeting would show it under your own voice; by default NexusVox leaves it out (see below).

## Record a meeting

- **Dashboard:** open the **Meetings** tab and press **Start recording**. A timer and a red indicator
  show that it runs. **Stop recording** ends it and starts the transcription; the progress shows in
  the same tab and the finished meeting appears under *Previous Meetings*.
- **Hotkey:** the meeting hotkey (default `Ctrl+Shift+F9`, `[meeting]` in `config.toml`, also editable
  in the Settings tab's Meetings card) starts and stops a meeting from anywhere. It is separate from the dictation
  hotkey and needs a key plus at least one modifier; a binding that would also start dictation is
  refused, and so is a dictation hotkey that the meeting hotkey would also start. While the consent hint is on, the hotkey opens the Recordings tab to start a meeting, so the
  hint is shown first; stopping always works straight from the hotkey. A short beep confirms start
  and stop, an error beep says it failed.

Each meeting is stored in its own folder `audio/meetings/meeting-YYYYMMDD-HHMMSS/` next to the
database: `mic.wav` and `system.wav` (the two tracks) and `meeting.json` while it is recorded. Once the
transcript is saved, the two tracks are deleted and a single `meeting.wav` (a playable mix of both) stays for
playback in the dashboard. *Store audio of meetings and uploads* in the Settings tab (Meetings card,
`[meeting].store_audio`, on by default) decides whether that mix is kept: off, it is deleted too and only the
transcript remains. The same switch covers uploaded files: on, NexusVox keeps its own playable copy of each in
`audio/uploads/` (16 kHz mono WAV, about 115 MB per hour) and never touches your original file; off, it keeps none.
Files uploaded with 1.0.5 or older have no audio. Turning the switch off does not touch audio that is already stored. If the transcription fails, nothing is deleted and *Transcribe*
in the pending list still works. If another file is still being transcribed when you stop, the
recording is kept in its folder, the dashboard says so and lists it under *Recorded, not yet transcribed*, where you can transcribe or delete it. The same list holds a meeting cut short because NexusVox quit, and one whose transcription failed. The hotkey beeps as for a normal stop.

Pick a microphone and an output device in the Settings tab (Meetings card) if the system defaults are not the ones you
use for the call. The output device is only *recorded*, never changed: choose the device the call is
played on.

## Live transcript

While a meeting records, the Recordings tab shows a live transcript: what you say under your own-voice label
(default `Speaker 1`), what everyone else says under `Others`, a few seconds behind the call. It is a preview. Both tracks are
cut into windows of about six seconds (at a pause where possible) and sent to the transcription model one
window at a time. Of your microphone only what sounds like speech is sent, and silent windows of the system audio
are skipped. The live text cannot tell the other participants apart (so they are all `Others`; the stored transcript numbers them `Speaker 2`, `Speaker 3`, ...), and has no echo filter and no
dictation filter, so your microphone may repeat what the speakers play and your dictation shows up under your own-voice label.

The transcript made after **Stop** is the stored one and does not depend on the live view. If the model
cannot keep up, the live view skips audio instead of falling behind; the tab then says how much it skipped and
shows the share of time the model spent on live windows. It is **off by default**, because
its load during a whole meeting is not measured yet: switch it on with *Show a live transcript while recording*
in the Recordings tab's recording options (▾ next to *Start recording*, `[meeting].live_transcript`); the change applies from the next meeting.

## Speakers

Your microphone is **Speaker 1**. Set **Meetings: name for your own voice** in the Settings tab
(`[meeting].own_voice_label`) to use a name instead; empty means `Speaker 1`. The system audio runs through
the same speaker detection as uploads (Parakeet in its Docker container, up to four voices) and becomes
**Speaker 2**, **Speaker 3**, ... Dictation keeps your chosen model, but the system audio of a meeting (and an upload with speaker
detection) is transcribed by Parakeet v3 when your model (Parakeet Ultra on the CPU, Whisper, a custom server) has no speaker detection: NexusVox starts the Parakeet
container for the job if it is not running, stops it again once the transcription is done, and says so in the notes
(your microphone track keeps your model; Parakeet covers 25 European languages). The installed app never starts the
container (one that is already running is used): without it a note says that speaker separation comes with NexusVox Pro
(or needs a valid licence) and that everyone on the system audio is **Speaker 2**; with a licensed Pro there is no
note. In a run from source, if speaker detection is unavailable
(CPU mode, no GPU, Docker missing, not enough VRAM, the Parakeet Ultra container on the port both share but not ready yet) or fails, your model is kept and everyone on the system audio is **Speaker 2** and the transcript still completes; a note says
why. The labels are stored the same way as for uploads, so the Recordings tab, TXT, SRT and VTT
exports and extensions all show the same names (the name of your own voice is stored with the meeting, so it
cannot get lost in an edit of the text). A name such as `Speaker 2` is refused, since another participant gets
that label. Speaker detection sends the whole system audio in one request, so a meeting longer than two hours
skips it and shows everyone on the system audio as Speaker 2, with a note. The setting is read when a meeting is transcribed: *Transcribe*
a meeting recorded earlier to get the new labels; nothing is changed automatically.

## What is transcribed

- **Your microphone: speech only.** It is silent or only noisy for most of a call, and a speech model now and then
  makes a word up from room noise or breathing, or loses a short "yes" inside a quiet minute. NexusVox therefore
  looks for speech first (Silero VAD, on your PC, no download) and transcribes only that, with half a second on each
  side; pauses under a second stay in. A few noises that sound like a voice can still come out as a filler such as
  "Mm", and a very short answer after a long silence is now and then still missed. Faint sound from your headset that reaches the microphone is real speech and is transcribed (see
  *Quality* below).
- **Parakeet on the GPU: short pieces.** Both tracks go to it in pieces of at most 20 seconds, cut at pauses. A
  longer stretch in one go can make it drift into another language, for example German with English terms coming
  out as English. Parakeet on the CPU already works this way.

The recorded audio is not changed, and speaker detection still hears the whole system audio.

## Order of the words

Your microphone and the system audio are transcribed separately and then merged by the time of each word.
Two things keep that order right:

- **The tracks are lined up first.** When your microphone also hears your speakers, NexusVox measures how late
  that sound reaches it (playback delay included, e.g. Bluetooth speakers) and delays the system audio by that
  much. With a headset there is nothing to measure, so it uses the input delays the two audio streams reported
  when the recording started (stored as `latency_s` per track in `meeting.json`). Those cover recording only:
  the playback delay of a Bluetooth headset is not known to Windows' recording streams and stays uncorrected.
  The playable `meeting.wav` is lined up the same way.
- **A turn is not split at its last word.** The speech engine's word timing is off by up to a few hundred
  milliseconds at a pause: the first word after it starts early, the last word before it runs on. So when
  someone starts speaking right as another finishes, the one who was speaking keeps the turn until their
  sentence is done. After a pause nobody holds the turn, and the words follow their times. When two people talk over each other, their words still alternate, each at most half a
  second from its time order.

Now and then the engine returns a word without a time. NexusVox then estimates it from the words around it, so the
order and the speakers stay right for the rest of the meeting. Only an engine that gives no word times at all (some
custom servers) leaves the two tracks one after the other.

**When the speakers could not be told apart**, or the tracks could not be merged by time, the recording says so above its
transcript and on its *Speakers* tab, with the reason, also when you open it again later. The *Speakers* tab then
names the rows for what they are, the recorded tracks, and counts no turns. If a stretch of the recording came back
without any word times, its words are placed by a guess, and the recording says how much of it that is. Dictation in
such a stretch stays in the transcript, because it cannot be told from what you said to the meeting.

## Leave dictation out of the transcript

While a meeting records, NexusVox stores the start and end of every dictation take in `meeting.json`
(`dictations`, seconds from the meeting start), whatever the setting. The **Leave dictation out of the
meeting transcript** switch in the Settings tab's Meetings card (`[meeting].leave_dictation_out`, on by default) decides
what the transcription does with them: on, the words of your own voice that fall inside a take (plus half a second
on each side) are dropped; off, they stay. The switch is read when the meeting is transcribed, so
*Transcribe* on a meeting recorded earlier uses the current setting. The recorded tracks are never
changed (they are deleted only after a successful transcription). If the speech engine returns no word timing, nothing can be removed and
the transcript says so in a note.

## Consent: tell everyone before you record

**Inform all participants before you record.** In Germany, recording the spoken word of others
without their consent can be a criminal offence (§ 201 StGB, violation of the confidentiality of the
spoken word), and other countries have comparable rules, some of them requiring every party to agree.
This is not legal advice; you are responsible for using the feature lawfully.

NexusVox shows this reminder before each recording from the dashboard. *Don't show this again* (or the
*Show the consent hint* toggle in the Settings tab's Meetings card, `[meeting].consent_hint`) turns it off.

## Quality: use a headset

- **Headset or earphones.** With speakers, the microphone also picks up the other participants and
  your transcript gets their words twice. NexusVox removes runs of such echo from your own voice, but a headset
  avoids it at the source and gives clean separation.
- **Bluetooth headsets drop in quality** while the microphone is in use: Windows switches them to the
  hands-free profile, which is narrow-band and sounds muffled, and the transcription suffers. Use the
  PC's own microphone, a wired headset or a USB headset for meetings, or a Bluetooth headset together
  with another microphone.
- Silence on the system track is normal: Windows delivers no audio while nothing plays, and NexusVox
  pads it so both tracks stay as long as the meeting.

## Delete a meeting

Every meeting and upload in the Recordings tab can be deleted (**⋯ > Delete…**), with a
confirmation in the page. It removes the entry and its audio: for an upload NexusVox's own copy (never your
original file), for a meeting the whole folder (whatever is left of `mic.wav`, `system.wav`, `meeting.wav` and `meeting.json`).
If an upload's copy cannot be deleted, for example because its drive is not connected, the entry stays and the page says why.
