# Security Policy

## Reporting a vulnerability

**Please do not open a public issue for a security problem.** A public issue is
visible to everyone the moment you file it, including anyone who would rather
exploit the bug than see it fixed.

Two private channels:

- **GitHub Private Vulnerability Reporting** — the *Security* tab of this
  repository, *Report a vulnerability*. Preferred, because the discussion stays
  attached to the code.
- **Email** — info@nightshift-ai.de

Useful things to include: what an attacker gains, the steps to reproduce it, the
NexusVox version, your Windows version, and whether you were on the CPU or the
GPU path. A proof of concept is welcome but not required — a clear description of
the mechanism is worth more than a script that only runs on your machine.

**What to expect.** NexusVox is actively maintained, but the
repository is not watched daily. A first reply
may take a couple of weeks. If a report is valid and the fix is small, it will be
made. If it is valid and the fix is large, that will be said plainly rather than
left open indefinitely. You are free to disclose publicly after 90 days
regardless of whether anything has happened — you do not need permission for
that, and asking you to wait longer would not be reasonable given the stated
maintenance level.

## Supported versions

Only the most recent release receives fixes. There are no maintenance branches
and no backports.

## What NexusVox does on your machine

Understanding the design makes it much easier to tell a real vulnerability from
intended behaviour. NexusVox is a desktop dictation tool, and its normal
operation involves capabilities that look alarming out of context:

- **Global hotkey listener.** A system-wide keyboard hook (pynput) watches for
  the configured modifier combination. It observes modifier state in order to
  detect press and release; it does not log the keys you type.
- **Microphone capture.** Audio is recorded only while the hotkey is held.
- **Clipboard access.** Text is injected by writing to the clipboard and sending
  `Ctrl+V`. Your previous clipboard contents are saved and restored afterwards,
  which means they pass through the process.
- **Synthetic input.** `SendInput`, with a `WM_PASTE` fallback, types into
  whatever window currently has focus. NexusVox does not choose that window.
- **Local dashboard.** A Flask server bound to `127.0.0.1:47392`, started on
  demand from the tray menu. Every request must carry a `127.0.0.1`/`localhost`
  Host header (against DNS rebinding), a matching Origin where the browser sends
  one, and a per-run session cookie that the browser only gets by opening the
  one-time link the tray builds. Other programs and web pages get 403. A process
  running as you can still read NexusVox's memory or database file directly, so
  on a shared or multi-user machine rely on OS account separation as before.
- **Local storage.** Transcriptions go into a SQLite database and recordings into
  an audio directory, both unencrypted, both readable by anything running as your
  user. Everything you have ever dictated is in there.
- **Optional inference containers.** The GPU backends are published on `127.0.0.1`
  ports 8002 and 8003, so only this PC reaches them; they are likewise
  unauthenticated. Removing `127.0.0.1:` from `docker/docker-compose.yml` opens
  them, without a password, to your network.
- **Network.** No telemetry, no accounts, no cloud transcription. The outbound
  traffic is downloading model weights from Hugging Face on first use, whatever
  Docker does when building images, and one more thing you start yourself: the
  *Send* button of the dashboard's Feedback tab posts your message, the NexusVox
  and Windows versions and the hardware tier to `nexusvox.app` over https, and
  your log only if you tick *Include log*. Dictated text and the Windows user name
  are removed from that log first; audio and transcripts are never sent. Nothing
  is sent until you click, and the tab shows the exact report beforehand. The app
  posts only to `nexusvox.app` (`APP_FEEDBACK_HOSTS` in `system/feedback_send.py`),
  whatever `[support].feedback_form_url` says. The other click-only requests are
  *Check for updates* in the dashboard's sidebar: one GET to `api.github.com` for
  the newest release (`system/update_check.py`), with no identifier of you or your
  PC; and, only after a second click on *Install update*, the download of that
  release's installer, `NexusVox-Update.exe` (a copy of `NexusVox-Setup.exe`; the setup is used when a release has
  no copy or the two differ) (`system/update_install.py`). The download is
  accepted only from this repository's release on `github.com` and GitHub's
  release-asset hosts, must match the size and SHA-256 GitHub announced, and is run
  only when Windows confirms a valid, timestamped Authenticode signature by
  NightShift AI GmbH; anything else is deleted unrun.

  NexusVox Pro adds one more connection, to `licence.nexusvox.app`, and only when
  Pro is installed. Starting a free trial sends the email address you type and a
  hashed device ID. Entering a licence key, listing or removing a PC, and asking
  for the mailed links that free a PC send the licence ID, a hashed device ID and
  the NexusVox version; the server then mails the licence's address the links.
  These are sent when you click. In the background, only a monthly licence
  contacts the server: while the app runs, about once a day (and again about an
  hour later if it got no answer) to confirm the subscription, with the same three
  values. A one-time licence and a trial make no background contact, and without a
  Pro licence nothing is sent in the background. As with any internet request, the
  server also sees your IP address. Audio and text are never part of it.

## Trust boundary

Everything above runs as your user, on your machine, inside your session.
NexusVox assumes that anything already running as your user is trusted. It is not
a sandbox and does not try to defend against local malware — if something hostile
is already executing under your account, it can read the database directly and
does not need to go through the dashboard to do it.

## In scope

- Remote or cross-origin access to the dashboard, or anything that reaches it
  from outside the loopback interface
- Escaping the intended trust boundary: privilege escalation, code execution
  triggered by a crafted audio file or a crafted transcription result
- Injection into a window other than the focused one, or injection the user did
  not initiate
- Credential or transcription leakage to any destination outside the machine
- A dependency vulnerability that is genuinely reachable through NexusVox

## Out of scope

- The capabilities listed under *What NexusVox does on your machine*, when
  behaving as described
- Attacks that require an attacker already running code as your user
- Vulnerabilities in the speech recognition models themselves — those belong to
  their publishers; see the model table in [README.md](README.md)
- Vulnerabilities in third-party dependencies with no reachable path through
  NexusVox — report those to the project that owns them
- Findings from an automated scanner with no demonstrated impact
