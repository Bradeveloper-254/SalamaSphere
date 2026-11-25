import hashlib
import json
from pathlib import Path
import tempfile
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from unittest.mock import patch

from accounts.models import User
from emergency_notifications.message_builder import build_emergency_access_url
from emergency_notifications.models import EmergencyNotification
from incidents.models import Incident
from incidents.models import IncidentAssignment
from dashboard.models import IncidentAuditEvent
from trusted_contacts.models import TrustedContact

from .models import Evidence, EvidenceAccessAudit, EvidenceTranscript
from .admin import EvidenceAccessAuditAdmin


User = get_user_model()


class IncidentEvidenceApiTests(TestCase):
    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.media_directory.cleanup)
        override = override_settings(MEDIA_ROOT=self.media_directory.name)
        override.enable()
        self.addCleanup(override.disable)

        self.user = User.objects.create_user(
            username="evidence_owner",
            email="evidence_owner@example.test",
            password="test-password",
        )
        self.other_user = User.objects.create_user(
            username="evidence_other",
            email="evidence_other@example.test",
            password="test-password",
        )
        self.incident = Incident.objects.create(
            user=self.user,
            source=Incident.IncidentSource.MOBILE,
            description="Uploaded video report",
            occurred_at=timezone.now() - timedelta(minutes=1),
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.upload_url = reverse(
            "evidence-upload",
            kwargs={"incident_id": self.incident.id},
        )

    def test_mobile_incident_owner_can_upload_list_and_view_video(self):
        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile(
                    "incident.webm",
                    b"video-data",
                    content_type="video/webm",
                ),
                "share_with": "authorities",
                "sha256_hash": hashlib.sha256(b"video-data").hexdigest(),
                "sha256_hash_type": "plaintext",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get(incident=self.incident)
        self.assertEqual(evidence.evidence_type, Evidence.EvidenceType.VIDEO)
        self.assertEqual(evidence.encryption_version, 1)
        self.assertEqual(
            evidence.sha256_hash,
            hashlib.sha256(b"video-data").hexdigest(),
        )
        with default_storage.open(evidence.storage_key, "rb") as stored:
            self.assertNotEqual(stored.read(), b"video-data")
        self.assertTrue(
            IncidentAuditEvent.objects.filter(
                incident=self.incident,
                action=IncidentAuditEvent.Action.EVIDENCE_UPLOADED,
                outcome=IncidentAuditEvent.Outcome.SUCCESS,
            ).exists()
        )

        listing = self.client.get(self.upload_url)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.data[0]["id"], str(evidence.id))
        audit = EvidenceAccessAudit.objects.get(
            evidence=evidence, action=EvidenceAccessAudit.Action.VIEWED
        )
        self.assertEqual(audit.user_id, self.user.pk)
        self.assertEqual(audit.incident_id, self.incident.pk)

        file_response = self.client.get(
            reverse(
                "evidence-file",
                kwargs={"evidence_id": evidence.id},
            )
        )
        self.assertEqual(file_response.status_code, 200)
        self.assertEqual(b"".join(file_response.streaming_content), b"video-data")
        self.assertTrue(EvidenceAccessAudit.objects.filter(
            evidence=evidence, action=EvidenceAccessAudit.Action.DOWNLOADED,
            outcome=EvidenceAccessAudit.Outcome.SUCCESS,
        ).exists())

        verification = self.client.get(
            reverse(
                "evidence-verify",
                kwargs={"incident_id": self.incident.id},
            )
        )
        self.assertEqual(verification.status_code, 200)
        self.assertTrue(verification.data["verified"])
        self.assertTrue(EvidenceAccessAudit.objects.filter(
            evidence=evidence, action=EvidenceAccessAudit.Action.VERIFIED,
        ).exists())

    def test_evidence_access_denial_is_audited(self):
        upload = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("clip.mp4", b"clip", content_type="video/mp4"),
                "sha256_hash": hashlib.sha256(b"clip").hexdigest(),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            }, format="multipart",
        )
        self.assertEqual(upload.status_code, 201)
        evidence = Evidence.objects.get()
        self.client.force_authenticate(user=self.other_user)
        response = self.client.get(reverse("evidence-file", kwargs={"evidence_id": evidence.id}))
        self.assertEqual(response.status_code, 404)
        audit = EvidenceAccessAudit.objects.get(
            evidence=evidence, action=EvidenceAccessAudit.Action.ACCESS_DENIED,
        )
        self.assertEqual(audit.outcome, EvidenceAccessAudit.Outcome.DENIED)
        self.assertEqual(audit.user_id, self.other_user.pk)

    def test_audit_admin_records_are_read_only(self):
        model_admin = EvidenceAccessAuditAdmin(EvidenceAccessAudit, None)
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))

    @patch("evidence.views.OpenAITranscriptionProvider.transcribe")
    def test_authorized_audio_transcription_stores_separate_reviewable_text(
        self, transcribe,
    ):
        transcribe.return_value = ("Habari, I need help.", "sw")
        uploaded = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("audio.wav", b"audio-bytes", content_type="audio/wav"),
                "sha256_hash": hashlib.sha256(b"audio-bytes").hexdigest(),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            }, format="multipart",
        )
        evidence = Evidence.objects.get()
        original_storage_key = evidence.storage_key
        response = self.client.post(
            reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk}),
            {"language": "auto"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        transcript = EvidenceTranscript.objects.get()
        self.assertEqual(transcript.transcript, "Habari, I need help.")
        self.assertEqual(transcript.language_source, "automatic")
        self.assertTrue(transcript.human_review_required)
        self.assertEqual(transcript.incident_id, evidence.incident_id)
        evidence.refresh_from_db()
        self.assertEqual(evidence.storage_key, original_storage_key)
        self.assertEqual(evidence.sha256_hash, hashlib.sha256(b"audio-bytes").hexdigest())
        transcribe.assert_called_once()

    @patch("evidence.views.OpenAITranscriptionProvider.transcribe")
    def test_transcription_denies_another_users_evidence(self, transcribe):
        self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
                "sha256_hash": hashlib.sha256(b"audio").hexdigest(),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            }, format="multipart",
        )
        evidence = Evidence.objects.get()
        self.client.force_authenticate(user=self.other_user)
        response = self.client.post(
            reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk}),
            {"language": "en"}, format="json",
        )
        self.assertEqual(response.status_code, 404)
        transcribe.assert_not_called()
        self.assertTrue(EvidenceAccessAudit.objects.filter(
            evidence=evidence, action=EvidenceAccessAudit.Action.ACCESS_DENIED,
        ).exists())

    @patch("evidence.views.OpenAITranscriptionProvider.transcribe")
    def test_recognition_failure_returns_clear_error_and_records_failure(self, transcribe):
        self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
                "sha256_hash": hashlib.sha256(b"audio").hexdigest(),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            }, format="multipart",
        )
        from .transcription import TranscriptionError
        transcribe.side_effect = TranscriptionError("no_speech_recognized")
        response = self.client.post(
            reverse("evidence-transcribe", kwargs={"evidence_id": Evidence.objects.get().pk}),
            {"language": "en"}, format="json",
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("could not process", response.data["error"])
        self.assertEqual(EvidenceTranscript.objects.get().status, "failed")

    def test_selected_languages_and_invalid_language(self):
        self.client.post(self.upload_url, {
            "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
        }, format="multipart")
        evidence = Evidence.objects.get()
        url = reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk})
        for lang in ("sw", "en"):
            with self.subTest(language=lang), patch("evidence.views.OpenAITranscriptionProvider.transcribe", return_value=("words", lang)) as provider:
                response = self.client.post(url, {"language": lang}, format="json")
                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.data["language"], lang)
                self.assertEqual(provider.call_args.args[3], lang)
        invalid = self.client.post(url, {"language": "xx"}, format="json")
        self.assertEqual(invalid.status_code, 400)

    def test_automatic_language_is_unknown_when_provider_omits_metadata(self):
        self.client.post(self.upload_url, {
            "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
        }, format="multipart")
        evidence = Evidence.objects.get()
        with patch("evidence.views.OpenAITranscriptionProvider.transcribe", return_value=("words", None)):
            response = self.client.post(reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk}), {"language": "auto"}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.data["language"])
        self.assertEqual(EvidenceTranscript.objects.get().language, "und")

    @patch("evidence.views.OpenAITranscriptionProvider.transcribe")
    def test_transcription_rejects_tampered_evidence_without_provider_call(self, provider):
        self.client.post(self.upload_url, {
            "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
        }, format="multipart")
        evidence = Evidence.objects.get()
        stored_path = Path(self.media_directory.name) / evidence.storage_key
        with stored_path.open("r+b") as stored:
            stored.seek(-1, 2)
            byte = stored.read(1)
            stored.seek(-1, 2)
            stored.write(bytes([byte[0] ^ 1]))
        response = self.client.post(reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk}), {"language": "en"}, format="json")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data["error_code"], "evidence_integrity_failed")
        provider.assert_not_called()

    def test_empty_audio_is_rejected_at_upload(self):
        response = self.client.post(self.upload_url, {
            "file": SimpleUploadedFile("empty.wav", b"", content_type="audio/wav"),
        }, format="multipart")
        self.assertEqual(response.status_code, 400)

    @patch("evidence.transcription.urlopen", side_effect=TimeoutError())
    @override_settings(OPENAI_API_KEY="test-key")
    def test_provider_timeout_is_reported_without_network_call(self, urlopen):
        from .transcription import OpenAITranscriptionProvider, TranscriptionError
        with self.assertRaises(TranscriptionError) as raised:
            OpenAITranscriptionProvider().transcribe(b"audio", "a.wav", "audio/wav")
        self.assertEqual(raised.exception.code, "provider_timeout")
        urlopen.assert_called_once()

    @patch("evidence.transcription.urlopen")
    @override_settings(OPENAI_API_KEY="test-key")
    def test_provider_parses_json_and_does_not_infer_language(self, urlopen):
        from .transcription import OpenAITranscriptionProvider
        class Reply:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return json.dumps({"text": "recognized"}).encode()
        urlopen.return_value = Reply()
        text, language = OpenAITranscriptionProvider().transcribe(b"audio", "a.wav", "audio/wav")
        self.assertEqual(text, "recognized")
        self.assertIsNone(language)
        body = urlopen.call_args.args[0].data
        self.assertNotIn(b"timestamp_granularities", body)
        self.assertIn(b'filename="a.wav"', body)

    @patch("evidence.transcription.urlopen")
    @override_settings(OPENAI_API_KEY="test-key")
    def test_provider_api_rejection_is_normalized(self, urlopen):
        from urllib.error import HTTPError
        from .transcription import OpenAITranscriptionProvider, TranscriptionError
        urlopen.side_effect = HTTPError("url", 400, "rejected", {}, None)
        with self.assertRaises(TranscriptionError) as raised:
            OpenAITranscriptionProvider().transcribe(b"audio", "a.wav", "audio/wav")
        self.assertEqual(raised.exception.code, "provider_request_failed")

    def test_upload_rejects_missing_malformed_or_mismatched_hash(self):
        for supplied in ("bad-hash", "0" * 64):
            data = {
                "file": SimpleUploadedFile(
                    "audio.wav", b"original-audio", content_type="audio/wav"
                ),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            }
            data["sha256_hash"] = supplied
            response = self.client.post(self.upload_url, data, format="multipart")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(Evidence.objects.count(), 0)

    def test_legacy_audio_upload_calculates_hash_when_client_does_not_send_one(self):
        body = b"wearable-audio"
        response = self.client.post(
            reverse("incident-audio", kwargs={"incident_id": self.incident.id}),
            {"file": SimpleUploadedFile("recording.wav", body, content_type="audio/wav")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Evidence.objects.get().sha256_hash, hashlib.sha256(body).hexdigest())

    def test_transcript_review_preserves_machine_text_and_history(self):
        self.client.post(self.upload_url, {
            "file": SimpleUploadedFile("audio.wav", b"audio", content_type="audio/wav"),
        }, format="multipart")
        evidence = Evidence.objects.get()
        with patch("evidence.views.OpenAITranscriptionProvider.transcribe", return_value=("machine words", "en")):
            response = self.client.post(reverse("evidence-transcribe", kwargs={"evidence_id": evidence.pk}), {"language": "en"}, format="json")
        self.assertEqual(response.status_code, 201)
        item = EvidenceTranscript.objects.get()
        review = self.client.put(reverse("evidence-transcript-review", kwargs={"transcript_id": item.pk}), {"transcript": "corrected words"}, format="json")
        self.assertEqual(review.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.transcript, "machine words")
        self.assertEqual(item.reviewed_transcript, "corrected words")
        history = self.client.get(reverse("evidence-transcripts", kwargs={"evidence_id": evidence.pk}))
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.data[0]["history"][0]["text"], "corrected words")

    def test_expected_hash_is_preserved_on_verification(self):
        expected = hashlib.sha256(b"video-data").hexdigest()
        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("recording.mp4", b"video-data", content_type="video/mp4"),
                "sha256_hash": expected,
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get()
        self.client.get(reverse("evidence-verify", kwargs={"incident_id": self.incident.id}))
        evidence.refresh_from_db()
        self.assertEqual(evidence.sha256_hash, expected)

    def test_modified_upload_bytes_fail_against_original_hash(self):
        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("recording.wav", b"modified", content_type="audio/wav"),
                "sha256_hash": hashlib.sha256(b"original").hexdigest(),
                "sha256_hash_type": "plaintext",
                "share_with": "authorities",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["verification_status"], "VERIFICATION_FAILED")

    def test_verification_rejects_evidence_attached_to_another_incident(self):
        other_incident = Incident.objects.create(
            user=self.user,
            source=Incident.IncidentSource.MOBILE,
            description="Different incident",
            occurred_at=timezone.now(),
        )
        response = self.client.get(
            reverse("evidence-verify", kwargs={"incident_id": other_incident.id})
        )
        self.assertEqual(response.status_code, 404)

    def test_tampered_encrypted_file_is_not_returned(self):
        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile(
                    "incident.mp4",
                    b"video-data",
                    content_type="video/mp4",
                ),
                "share_with": "authorities",
                "sha256_hash": hashlib.sha256(b"video-data").hexdigest(),
                "sha256_hash_type": "plaintext",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get(incident=self.incident)
        stored_path = Path(self.media_directory.name) / evidence.storage_key
        with stored_path.open("r+b") as stored:
            stored.seek(-1, 2)
            final_byte = stored.read(1)
            stored.seek(-1, 2)
            stored.write(bytes([final_byte[0] ^ 1]))

        file_response = self.client.get(
            reverse(
                "evidence-file",
                kwargs={"evidence_id": evidence.id},
            )
        )

        self.assertEqual(file_response.status_code, 409)
        evidence.refresh_from_db()
        self.assertEqual(
            evidence.verification_status,
            Evidence.VerificationStatus.MISMATCH,
        )

    def test_management_command_encrypts_legacy_plaintext_evidence(self):
        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile(
                    "incident.mp4",
                    b"legacy-video-data",
                    content_type="video/mp4",
                ),
                "share_with": "authorities",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get(incident=self.incident)
        default_storage.delete(evidence.storage_key)
        default_storage.save(
            evidence.storage_key,
            ContentFile(b"legacy-video-data"),
        )
        evidence.encryption_version = 0
        evidence.save(update_fields=["encryption_version"])

        call_command("encrypt_legacy_evidence")

        evidence.refresh_from_db()
        self.assertEqual(evidence.encryption_version, 1)
        with default_storage.open(evidence.storage_key, "rb") as stored:
            self.assertNotEqual(stored.read(), b"legacy-video-data")
        file_response = self.client.get(
            reverse(
                "evidence-file",
                kwargs={"evidence_id": evidence.id},
            )
        )
        self.assertEqual(file_response.status_code, 200)
        self.assertEqual(
            b"".join(file_response.streaming_content),
            b"legacy-video-data",
        )

    def test_upload_rejects_contacts_not_owned_by_the_user(self):
        contact = TrustedContact.objects.create(
            user=self.other_user,
            name="Other user's contact",
            phone_number="+254700000000",
        )

        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile(
                    "incident.mp4",
                    b"video-data",
                    content_type="video/mp4",
                ),
                "share_with": "trusted_contacts",
                "trusted_contact_ids[0]": str(contact.id),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Evidence.objects.filter(incident=self.incident).exists())

    def test_selected_trusted_contact_is_saved_with_uploaded_evidence(self):
        contact = TrustedContact.objects.create(
            user=self.user,
            name="Trusted friend",
            phone_number="+254700000000",
            is_active=True,
        )

        response = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile(
                    "incident.mp4",
                    b"video-data",
                    content_type="video/mp4",
                ),
                "share_with": "trusted_contacts",
                "trusted_contact_ids[0]": str(contact.id),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get(incident=self.incident)
        self.assertEqual(evidence.metadata["share_with"], "trusted_contacts")
        self.assertEqual(
            evidence.metadata["trusted_contact_ids"],
            [contact.id],
        )

    def test_other_user_cannot_list_or_view_incident_evidence(self):
        self.client.force_authenticate(user=self.other_user)

        response = self.client.get(self.upload_url)

        self.assertEqual(response.status_code, 404)
        audio_response = self.client.get(
            reverse(
                "incident-audio",
                kwargs={"incident_id": self.incident.id},
            )
        )
        self.assertEqual(audio_response.status_code, 404)

    def test_admin_and_assigned_authority_can_play_uploaded_incident_audio(self):
        upload = self.client.post(
            reverse(
                "incident-audio",
                kwargs={"incident_id": self.incident.id},
            ),
            {
                "file": SimpleUploadedFile(
                    "incident.wav",
                    b"audio-data",
                    content_type="audio/wav",
                ),
            },
            format="multipart",
        )
        self.assertEqual(upload.status_code, 201, upload.data)

        admin = User.objects.create_user(
            username="evidence_admin",
            email="evidence_admin@example.test",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        authority = User.objects.create_user(
            username="evidence_authority",
            email="evidence_authority@example.test",
            role=User.Role.AUTHORITY,
            authority_status=User.AuthorityStatus.APPROVED,
        )
        IncidentAssignment.objects.create(
            incident=self.incident,
            authority=authority,
            assigned_by=admin,
        )
        audio_url = reverse(
            "incident-audio",
            kwargs={"incident_id": self.incident.id},
        )

        for user in (admin, authority):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user=user)
                response = self.client.get(audio_url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    b"".join(response.streaming_content),
                    b"audio-data",
                )

    def test_admin_and_assigned_authority_can_open_audio_and_video_evidence(self):
        audio = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("incident.wav", b"audio-data", content_type="audio/wav"),
                "share_with": "authorities",
            },
            format="multipart",
        )
        video = self.client.post(
            self.upload_url,
            {
                "file": SimpleUploadedFile("incident.mp4", b"video-data", content_type="video/mp4"),
                "share_with": "authorities",
            },
            format="multipart",
        )
        self.assertEqual(audio.status_code, 201, audio.data)
        self.assertEqual(video.status_code, 201, video.data)
        admin = User.objects.create_user(
            username="generic_evidence_admin",
            email="generic_evidence_admin@example.test",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        authority = User.objects.create_user(
            username="generic_evidence_authority",
            email="generic_evidence_authority@example.test",
            role=User.Role.AUTHORITY,
            authority_status=User.AuthorityStatus.APPROVED,
        )
        IncidentAssignment.objects.create(
            incident=self.incident, authority=authority, assigned_by=admin,
        )
        for user in (admin, authority):
            self.client.force_authenticate(user=user)
            listing = self.client.get(self.upload_url)
            self.assertEqual(listing.status_code, 200, listing.data)
            self.assertEqual(len(listing.data), 2)
            for item, expected in zip(listing.data, (b"audio-data", b"video-data")):
                response = self.client.get(
                    reverse("evidence-file", kwargs={"evidence_id": item["id"]}),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b"".join(response.streaming_content), expected)

    @patch("emergency_notifications.dispatcher.dispatch_incident_notifications")
    def test_audio_upload_does_not_retrigger_pending_notifications(
        self,
        dispatch_notifications,
    ):
        self.incident.source = Incident.IncidentSource.WEARABLE
        self.incident.is_sos = False
        self.incident.save(update_fields=["source", "is_sos"])
        contact = TrustedContact.objects.create(
            user=self.user,
            name="Trusted friend",
            phone_number="+254733333333",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
            consent_confirmed_at=timezone.now(),
        )
        EmergencyNotification.objects.create(
            incident=self.incident,
            recipient=contact,
            channel="sms",
            status=EmergencyNotification.Status.PENDING,
        )

        response = self.client.post(
            reverse(
                "incident-audio",
                kwargs={"incident_id": self.incident.id},
            ),
            {
                "file": SimpleUploadedFile(
                    "incident.wav",
                    b"audio-data",
                    content_type="audio/wav",
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        dispatch_notifications.assert_not_called()

    @override_settings(
        SALAMASPHERE_PUBLIC_BASE_URL="https://api.salama.example",
    )
    def test_trusted_contact_link_opens_location_and_streams_audio(self):
        contact = TrustedContact.objects.create(
            user=self.user,
            name="Trusted friend",
            phone_number="+254711111111",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
            consent_confirmed_at=timezone.now(),
        )
        self.incident.latitude = -1.286389
        self.incident.longitude = 36.817223
        self.incident.save(update_fields=["latitude", "longitude"])
        upload = self.client.post(
            reverse(
                "incident-audio",
                kwargs={"incident_id": self.incident.id},
            ),
            {
                "file": SimpleUploadedFile(
                    "incident.wav",
                    b"audio-data",
                    content_type="audio/wav",
                ),
            },
            format="multipart",
        )
        self.assertEqual(upload.status_code, 201, upload.data)

        link = build_emergency_access_url(self.incident, contact)
        token = link.rstrip("/").rsplit("/", 1)[-1]
        self.client.force_authenticate(user=None)
        page = self.client.get(
            reverse("emergency-incident-link", kwargs={"token": token}),
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"evidence_owner may be in danger", page.content)
        self.assertIn(b"Open incident location in Google Maps", page.content)
        self.assertIn(b"Download recorded audio", page.content)
        self.assertEqual(page["Cache-Control"], "private, no-store")

        audio = self.client.get(
            reverse("emergency-incident-audio", kwargs={"token": token}),
        )
        self.assertEqual(audio.status_code, 200)
        self.assertEqual(b"".join(audio.streaming_content), b"audio-data")
        anonymous_audit = EvidenceAccessAudit.objects.filter(
            evidence=Evidence.objects.get(),
            action=EvidenceAccessAudit.Action.AUDIO_ACCESSED,
            outcome=EvidenceAccessAudit.Outcome.SUCCESS,
        ).latest("occurred_at")
        self.assertIsNone(anonymous_audit.user_id)

    @override_settings(
        SALAMASPHERE_PUBLIC_BASE_URL="https://api.salama.example",
    )
    def test_emergency_link_rejects_disabled_contact(self):
        contact = TrustedContact.objects.create(
            user=self.user,
            name="Trusted friend",
            phone_number="+254722222222",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
            consent_confirmed_at=timezone.now(),
        )
        link = build_emergency_access_url(self.incident, contact)
        token = link.rstrip("/").rsplit("/", 1)[-1]
        contact.is_active = False
        contact.save(update_fields=["is_active"])

        self.client.force_authenticate(user=None)
        response = self.client.get(
            reverse("emergency-incident-link", kwargs={"token": token}),
        )

        self.assertEqual(response.status_code, 404)
