import django, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ["DJANGO_ALLOWED_HOSTS"] = "localhost,127.0.0.1,testserver"
django.setup()
from django.test import Client
c = Client(HTTP_HOST="127.0.0.1")
r = c.post("/api/accounts/password-reset/", '{"email":"minyatabradley@gmail.com"}', content_type="application/json")
print("STATUS:", r.status_code)
print("BODY:", r.content.decode()[:400])
