import django, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.test import Client
c = Client(HTTP_HOST="127.0.0.1")
r = c.post("/api/accounts/register/", '{"username":"testuser99","email":"testuser99@example.com","password":"StrongPass123!","role":"survivor"}', content_type="application/json")
print("STATUS:", r.status_code)
print("BODY:", r.content.decode()[:300])
