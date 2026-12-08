"""Fix wyoming-microsoft-stt 1.3.10 returning the previous transcript.

Upstream keeps the last recognised result in self._results and never clears it, so a request in
which Azure recognises nothing (silence, noise, a cut-off recording) returns the previous
request's text. Each request now collects its own results; all recognised segments are joined
(upstream kept only the last segment, dropping the start of anything said with a pause).
Azure cancellations are logged with their reason (upstream logged them only in debug, without it).

Failures are reported (1.3.10.3): upstream answers "" both when nothing was said and when Azure refused (quota, network,
key), and never answers at all if it raises. Now an Azure error, or no end of recognition within 8 s, gives a Wyoming
`error` event and a closed connection, so Smart STT can send the recording to its fallback. The recognizer is also
released after each request, so its Azure connection does not linger (the free tier allows one at a time).
"""

import pathlib

import wyoming_microsoft_stt.handler as handler
import wyoming_microsoft_stt.microsoft_stt as mod

STT_EDITS = [
    (
        """        self._speech_recognizer.canceled.connect(
            lambda evt: _LOGGER.debug(f"CANCELED {evt}")
        )
""",
        """        errors = []  # this request only, like results below
        self._errors = errors

        def canceled(evt):
            details = evt.cancellation_details
            if details.reason != speechsdk.CancellationReason.Error:
                return  # EndOfStream: the normal end of a recording
            errors.append(details.error_details or str(details.code))
            _LOGGER.warning(
                "Azure canceled recognition: reason=%s code=%s details=%s",
                details.reason, details.code, details.error_details,
            )

        self._speech_recognizer.canceled.connect(canceled)
""",
    ),
    (
        """        def recognized(event: speechsdk.SpeechRecognitionEventArgs):
            _LOGGER.debug(f"{event.result}")
            self._results = event.result
""",
        """        results = []  # this request only: late events from an old recognizer cannot leak in
        self._results = results

        def recognized(event: speechsdk.SpeechRecognitionEventArgs):
            _LOGGER.debug(f"{event.result}")
            results.append(event.result)
""",
    ),
    (
        """            if self._results is None:
                _LOGGER.debug("No results from transcription.")
                return ""

            return self._results.text
""",
        """            texts = [
                r.text
                for r in (self._results or [])
                if r.reason == speechsdk.ResultReason.RecognizedSpeech and r.text
            ]
            self._results = None
            if self._errors:
                raise RuntimeError(f"Azure: {self._errors[0]}")
            if not texts:
                _LOGGER.debug("No results from transcription.")
                return ""

            return " ".join(texts)
""",
    ),
    (
        """            while not self.recognition_done:
                time.sleep(0.01)
""",
        """            deadline = time.monotonic() + 8
            while not self.recognition_done:
                if time.monotonic() > deadline:
                    raise RuntimeError("Azure did not finish within 8 s")
                time.sleep(0.01)
""",
    ),
    (
        """            _LOGGER.error(f"Failed to transcribe audio: {e}")
            return ""
""",
        """            _LOGGER.error(f"Failed to transcribe audio: {e}")
            raise
        finally:
            self._speech_recognizer = None
""",
    ),
]

HANDLER_EDITS = [
    (
        "from wyoming.event import Event\n",
        "from wyoming.error import Error\nfrom wyoming.event import Event\n",
    ),
    (
        """                    _LOGGER.error(f"Failed to transcribe audio: {e}")
                    return True
""",
        """                    await self.write_event(Error(text=str(e), code="azure").event())
                    return False
""",
    ),
]

for module, edits in ((mod, STT_EDITS), (handler, HANDLER_EDITS)):
    path = pathlib.Path(module.__file__)
    src = path.read_text()
    for old, new in edits:
        if src.count(old) != 1:
            raise SystemExit(f"patch_stt: upstream code changed, cannot apply:\n{old}")
        src = src.replace(old, new)
    path.write_text(src)
    print(f"patch_stt: patched {path}")
