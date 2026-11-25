import json
import logging
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings


logger = logging.getLogger(__name__)


class TranscriptionError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class OpenAITranscriptionProvider:
    endpoint = "https://api.openai.com/v1/audio/transcriptions"

    def transcribe(self, audio_bytes, filename, mime_type, language=None):
        token = settings.OPENAI_API_KEY
        if not token:
            raise TranscriptionError("provider_not_configured")

        boundary = "SalamaSphereTranscriptionBoundary"
        # The provider uses the uploaded filename extension to identify the
        # codec.  The old hard-coded name ("audio") caused valid WAV/M4A
        # uploads to be rejected as an unknown format.
        safe_name = Path(filename or "audio.wav").name
        safe_name = safe_name.replace('"', "")
        if not Path(safe_name).suffix:
            safe_name += ".wav" if mime_type in {"audio/wav", "audio/x-wav"} else ".m4a"
        parts = []
        def field(name, value):
            parts.extend([
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode(),
                str(value).encode(), b"\r\n",
            ])
        field("model", settings.SPEECH_TO_TEXT_MODEL)
        field("response_format", "json")
        if language:
            field("language", language)
        parts.extend([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\nContent-Type: {mime_type}\r\n\r\n".encode(),
            audio_bytes,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ])
        request = Request(
            self.endpoint,
            data=b"".join(parts),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=90) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            logger.warning("Speech provider returned HTTP %s", exc.code)
            raise TranscriptionError("provider_request_failed") from exc
        except TimeoutError as exc:
            logger.warning("Speech provider request timed out")
            raise TranscriptionError("provider_timeout") from exc
        except (URLError, OSError, ValueError) as exc:
            logger.warning("Speech provider request failed (%s)", type(exc).__name__)
            raise TranscriptionError("provider_unavailable") from exc

        transcript = payload.get("text")
        if not isinstance(transcript, str) or not transcript.strip():
            raise TranscriptionError("no_speech_recognized")
        detected = payload.get("language")
        if not detected:
            detected = None
        return transcript.strip(), detected
