import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from rest_framework.test import APIClient

from accounts.models import User
from devices.models import WearableDevice
from dashboard.models import IncidentAuditEvent
from emergency_notifications.models import EmergencyNotification
from notifications.models import Notification
from threat_analysis.models import ThreatAssessment
from trusted_contacts.models import TrustedContact
from .models import Incident, IncidentLocation


class IncidentAPITest(TestCase):

    def setUp(self):
        self.client = APIClient()

        self.user = User.objects.create_user(
            username="incident_api_user",
            email="incident_api@example.com",
            password="TestPassword123!",
        )

        self.device = WearableDevice.objects.create(
            owner=self.user,
            device_name="Test SalamaSphere Wearable",
            device_identifier="SALAMA-TEST-001",
            firmware_version="1.0.0",
            status=WearableDevice.DeviceStatus.ACTIVE,
        )

        self.client.force_authenticate(user=self.user)

        self.endpoint = reverse("incident-list-create")

    def test_anonymous_user_cannot_list_incidents(self):
        self.client.force_authenticate(user=None)

        response = self.client.get(self.endpoint)

        self.assertIn(response.status_code, [401, 403])

    def test_admin_can_list_and_retrieve_survivor_incidents(self):
        survivor = User.objects.create_user(
            username="admin_visible_survivor",
            email="admin_visible_survivor@example.com",
            password="test-password",
            role=User.Role.SURVIVOR,
        )
        incident = Incident.objects.create(
            user=survivor,
            source=Incident.IncidentSource.MOBILE,
            description="Survivor report for admin review",
            occurred_at=timezone.now(),
        )
        admin = User.objects.create_user(
            username="incident_view_admin",
            email="incident_view_admin@example.com",
            password="test-password",
            role=User.Role.ADMIN,
            is_staff=True,
        )
        self.client.force_authenticate(user=admin)

        list_response = self.client.get(self.endpoint)
        detail_response = self.client.get(
            reverse("incident-detail", kwargs={"id": incident.id}),
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertIn(
            str(incident.id),
            {item["id"] for item in list_response.data},
        )
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(detail_response.data["id"], str(incident.id))
        self.assertEqual(
            detail_response.data["survivor_phone_number"],
            survivor.phone_number,
        )

        update_response = self.client.patch(
            reverse("incident-detail", kwargs={"id": incident.id}),
            {"description": "Changed by administrator"},
            format="json",
        )
        self.assertEqual(update_response.status_code, 403)
        incident.refresh_from_db()
        self.assertEqual(
            incident.description,
            "Survivor report for admin review",
        )

    def test_first_submission_creates_incident(self):
        event_id = str(uuid.uuid4())

        response = self.client.post(
            self.endpoint,
            self.build_payload(event_id),
            format="json",
        )

        self.assertEqual(response.status_code, 201)

        self.assertEqual(
            Incident.objects.filter(
                user=self.user,
                client_event_id=event_id,
            ).count(),
            1,
        )
        incident = Incident.objects.get(client_event_id=event_id)
        self.device.refresh_from_db()
        self.assertIsNotNone(self.device.last_seen_at)
        assessment = ThreatAssessment.objects.get(incident=incident)
        self.assertEqual(assessment.final_level, incident.threat_level)
        self.assertTrue(
            IncidentAuditEvent.objects.filter(
                incident=incident,
                action=IncidentAuditEvent.Action.INCIDENT_CREATED,
                outcome=IncidentAuditEvent.Outcome.SUCCESS,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user,
                incident=incident,
            ).exists()
        )

    def test_keywords_escalate_a_reported_threat_and_are_saved(self):
        response = self.client.post(
            self.endpoint,
            {
                **self.build_payload(str(uuid.uuid4())),
                "threat_level": "low",
                "description": "The person threatened to kill me.",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        incident = Incident.objects.get(pk=response.data["id"])
        assessment = ThreatAssessment.objects.get(incident=incident)
        self.assertEqual(incident.threat_level, Incident.ThreatLevel.HIGH)
        self.assertEqual(assessment.suggested_level, "high")
        self.assertTrue(assessment.needs_review)
        self.assertIn(
            "kill me",
            assessment.indicators["keyword_matches"]["high"],
        )
        self.assertIn(
            "threatened",
            assessment.indicators["keyword_matches"]["medium"],
        )

    def test_incident_rejects_invalid_coordinates_and_accuracy(self):
        payload = self.build_payload(str(uuid.uuid4()))
        payload.update(latitude=91, longitude=36, location_accuracy_m=-1)

        response = self.client.post(
            self.endpoint,
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Incident.objects.exists())

    def test_mobile_report_can_be_created_without_a_wearable(self):
        response = self.client.post(
            self.endpoint,
            {
                "source": Incident.IncidentSource.MOBILE,
                "threat_level": Incident.ThreatLevel.MEDIUM,
                "description": "Mobile evidence report",
                "occurred_at": timezone.now().isoformat(),
                "latitude": -1.2864123456789,
                "longitude": 36.8172123456789,
                "location_accuracy_m": 8.5,
                "location_source": "mobile_gps",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        incident = Incident.objects.get(id=response.data["id"])
        self.assertIsNone(incident.device_id)
        self.assertEqual(incident.user_id, self.user.id)
        self.assertEqual(str(incident.latitude), "-1.286412")
        self.assertEqual(str(incident.longitude), "36.817212")
        self.assertEqual(
            response.data["location_map_url"],
            "https://www.google.com/maps/search/?api=1&query="
            "-1.286412,36.817212",
        )
        self.assertEqual(incident.location_accuracy_m, 8.5)
        self.assertEqual(incident.location_source, "mobile_gps")

    def test_wearable_incident_rounds_coordinates_and_returns_map_link(self):
        response = self.client.post(
            self.endpoint,
            {
                **self.build_payload(str(uuid.uuid4())),
                "latitude": -1.2864123456789,
                "longitude": 36.8172123456789,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        incident = Incident.objects.get(id=response.data["id"])
        self.assertEqual(str(incident.latitude), "-1.286412")
        self.assertEqual(str(incident.longitude), "36.817212")
        self.assertEqual(
            response.data["location_map_url"],
            "https://www.google.com/maps/search/?api=1&query="
            "-1.286412,36.817212",
        )

    def test_repeated_submission_does_not_create_duplicate(self):
        event_id = str(uuid.uuid4())
        payload = self.build_payload(event_id)

        first_response = self.client.post(
            self.endpoint,
            payload,
            format="json",
        )

        self.assertEqual(
            first_response.status_code,
            201,
            msg=str(first_response.data),
        )

        second_response = self.client.post(
            self.endpoint,
            payload,
            format="json",
        )

        self.assertEqual(
            second_response.status_code,
            200,
            msg=str(second_response.data),
        )

        self.assertEqual(
            str(first_response.data["id"]),
            str(second_response.data["id"]),
        )

        self.assertEqual(
            Incident.objects.filter(
                user=self.user,
                client_event_id=event_id,
            ).count(),
            1,
        )

    def test_inactive_device_cannot_submit_incident(self):
        self.device.status = WearableDevice.DeviceStatus.INACTIVE
        self.device.save()

        response = self.client.post(
            self.endpoint,
            self.build_payload(str(uuid.uuid4())),
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    def test_user_cannot_submit_with_another_users_device(self):
        other_user = User.objects.create_user(
            username="foreign_device_owner",
            email="foreign_device@example.com",
            password="test-password",
        )
        foreign_device = WearableDevice.objects.create(
            owner=other_user,
            device_name="Another user's wearable",
            device_identifier="SALAMA-FOREIGN-001",
            status=WearableDevice.DeviceStatus.ACTIVE,
        )
        payload = self.build_payload(str(uuid.uuid4()))
        payload["device_identifier"] = foreign_device.device_identifier

        response = self.client.post(
            self.endpoint,
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Incident.objects.exists())

    def test_wearable_sos_queues_notifications_for_consented_contact(self):
        TrustedContact.objects.create(
            user=self.user,
            name="Trusted contact",
            phone_number="+254700000000",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
        )

        response = self.client.post(
            self.endpoint,
            {
                **self.build_payload(str(uuid.uuid4())),
                "is_sos": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, msg=str(response.data))
        self.assertTrue(response.data["is_sos"])
        self.assertEqual(
            EmergencyNotification.objects.filter(
                incident_id=response.data["id"],
                status=EmergencyNotification.Status.PENDING,
            ).count(),
            1,
        )

    @patch("incidents.views.dispatch_incident_notifications")
    def test_wearable_sos_dispatches_after_successful_creation(self, dispatch):
        TrustedContact.objects.create(
            user=self.user,
            name="Trusted contact",
            phone_number="+254700000000",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
        )
        device_identifier = "SALAMA-AUTO-CLAIM-001"
        registration_response = self.client.post(
            reverse("device-register"),
            {
                "device_name": "SalamaSphere wearable",
                "device_identifier": device_identifier,
                "firmware_version": "unknown",
            },
            format="json",
        )
        self.assertEqual(
            registration_response.status_code,
            201,
            msg=str(registration_response.data),
        )
        payload = self.build_payload(str(uuid.uuid4()))
        payload["device_identifier"] = device_identifier

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.endpoint,
                {
                    **payload,
                    "is_sos": True,
                    "latitude": -1.286389,
                    "longitude": 36.817223,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201, msg=str(response.data))
        dispatch.assert_called_once_with(
            Incident.objects.get(pk=response.data["id"]).pk
        )
        notification = EmergencyNotification.objects.get(
            incident_id=response.data["id"],
        )
        self.assertEqual(
            notification.status,
            EmergencyNotification.Status.PENDING,
        )

    @patch("incidents.views.dispatch_incident_notifications")
    def test_sos_queues_sms_and_voice_for_web_dispatch(self, dispatch):
        TrustedContact.objects.create(
            user=self.user,
            name="Trusted contact",
            phone_number="+254700000000",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
            receive_voice_calls=True,
            voice_consent_confirmed_at=timezone.now(),
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.endpoint,
                {
                    **self.build_payload(str(uuid.uuid4())),
                    "is_sos": True,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201, response.data)
        dispatch.assert_called_once_with(
            Incident.objects.get(pk=response.data["id"]).pk
        )
        notifications = EmergencyNotification.objects.filter(
            incident_id=response.data["id"],
        )
        self.assertEqual(notifications.count(), 2)
        self.assertFalse(
            notifications.exclude(
                status=EmergencyNotification.Status.PENDING
            ).exists()
        )

    def test_mobile_sos_without_wearable_queues_alerts(self):
        TrustedContact.objects.create(
            user=self.user,
            name="Trusted contact",
            phone_number="+254700000000",
            is_active=True,
            receive_sos_alerts=True,
            consent_confirmed=True,
        )
        payload = self.build_payload(str(uuid.uuid4()))
        payload.update(source="mobile", is_sos=True)
        payload.pop("device_identifier")

        response = self.client.post(
            self.endpoint,
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, 201, msg=str(response.data))
        self.assertTrue(response.data["is_sos"])
        self.assertEqual(
            EmergencyNotification.objects.filter(
                incident_id=response.data["id"],
                status=EmergencyNotification.Status.PENDING,
            ).count(),
            1,
        )

    def test_sos_status_cannot_be_changed_after_creation(self):
        response = self.client.post(
            self.endpoint,
            self.build_payload(str(uuid.uuid4())),
            format="json",
        )
        self.assertEqual(response.status_code, 201)

        update_response = self.client.patch(
            f"{self.endpoint}{response.data['id']}/",
            {"is_sos": True},
            format="json",
        )

        self.assertEqual(update_response.status_code, 400)

    def build_payload(self, event_id):
        return {
            "client_event_id": event_id,
            "device_identifier": self.device.device_identifier,
            "source": "wearable",
            "threat_level": "medium",
            "description": "Synthetic incident for automated testing.",
            "occurred_at": timezone.now().isoformat(),
        }


class IncidentModelTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="incident_model_user",
            email="incident_model@example.com",
            password="TestPassword123!",
        )

    def test_incident_can_be_created(self):
        incident = Incident.objects.create(
            user=self.user,
            source=Incident.IncidentSource.MOBILE,
            threat_level=Incident.ThreatLevel.HIGH,
            occurred_at=timezone.now() - timedelta(minutes=5),
            description="Synthetic test incident.",
        )

        self.assertEqual(
            incident.threat_level,
            Incident.ThreatLevel.HIGH,
        )

        self.assertEqual(incident.user, self.user)


class IncidentLocationAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            username="location_owner",
            email="location_owner@example.com",
            password="TestPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="location_other",
            email="location_other@example.com",
            password="TestPassword123!",
        )
        self.incident = Incident.objects.create(
            user=self.owner,
            source=Incident.IncidentSource.MOBILE,
            is_sos=True,
            occurred_at=timezone.now(),
        )
        self.endpoint = reverse(
            "incident-location-history",
            kwargs={"incident_id": self.incident.pk},
        )
        self.client.force_authenticate(user=self.owner)

    def _payload(self, **overrides):
        return {
            "client_location_id": str(uuid.uuid4()),
            "latitude": -1.2921,
            "longitude": 36.8219,
            "accuracy_m": 8.2,
            "captured_at": timezone.now().isoformat(),
            "speed_mps": 1.5,
            "bearing_degrees": 92.0,
            "source": "phone_gps",
            **overrides,
        }

    def test_owner_can_append_location_and_latest_fields_update(self):
        response = self.client.post(self.endpoint, self._payload(), format="json")

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(IncidentLocation.objects.filter(incident=self.incident).count(), 1)
        self.incident.refresh_from_db()
        self.assertEqual(float(self.incident.latitude), -1.2921)
        self.assertEqual(float(self.incident.longitude), 36.8219)
        self.assertIsNotNone(self.incident.location_captured_at)

        latest = self.client.get(reverse(
            "incident-location-latest",
            kwargs={"incident_id": self.incident.pk},
        ))
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.data["latest"]["id"], response.data["id"])
        self.assertFalse(latest.data["is_stale"])

    def test_duplicate_client_location_id_is_idempotent(self):
        payload = self._payload()
        first = self.client.post(self.endpoint, payload, format="json")
        second = self.client.post(self.endpoint, payload, format="json")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(IncidentLocation.objects.filter(incident=self.incident).count(), 1)

    def test_other_user_cannot_read_or_write_incident_location(self):
        self.client.force_authenticate(user=self.other_user)

        write = self.client.post(self.endpoint, self._payload(), format="json")
        read = self.client.get(self.endpoint)

        self.assertEqual(write.status_code, 404)
        self.assertEqual(read.status_code, 404)

    def test_closed_incident_rejects_updates(self):
        self.incident.status = Incident.IncidentStatus.CLOSED
        self.incident.save(update_fields=["status"])
        response = self.client.post(self.endpoint, self._payload(), format="json")
        self.assertEqual(response.status_code, 409)

    def test_rejects_future_timestamp(self):
        response = self.client.post(
            self.endpoint,
            self._payload(captured_at=(timezone.now() + timedelta(hours=1)).isoformat()),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
