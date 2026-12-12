import unittest

import requests

from obs_http_auth_probe import classify_page, extract_oidc_form


OIDC_RESPONSE = """<!doctype html>
<html>
<head><title>OIDC Form_Post Response</title></head>
<body onload="document.forms[0].submit()">
<form method="POST" action="https://obs.sabis.sakarya.edu.tr/signin-oidc">
  <input type="hidden" name="code" value="TEST_AUTH_CODE">
  <input type="hidden" name="iss" value="https://giris.sabis.sakarya.edu.tr/realms/sabis">
  <input type="hidden" name="state" value="TEST_STATE">
  <input type="hidden" name="session_state" value="TEST_SESSION_STATE">
</form>
</body>
</html>
"""


def make_response(body):
    response = requests.Response()
    response.status_code = 200
    response.url = (
        "https://giris.sabis.sakarya.edu.tr/realms/sabis/"
        "login-actions/authenticate"
    )
    response._content = body.encode("utf-8")
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.history = []
    return response


class OIDCFormParserTests(unittest.TestCase):
    def test_classifies_oidc_form_post_response(self):
        result = classify_page(make_response(OIDC_RESPONSE))
        self.assertEqual(result["page_type"], "oidc_form_post_response")

    def test_extracts_expected_hidden_fields(self):
        form = extract_oidc_form(make_response(OIDC_RESPONSE))
        self.assertIsNotNone(form)
        self.assertEqual(form["method"], "post")
        self.assertEqual(
            form["action"],
            "https://obs.sabis.sakarya.edu.tr/signin-oidc",
        )
        self.assertEqual(
            set(form["fields"]),
            {"code", "iss", "state", "session_state"},
        )
        self.assertEqual(form["fields"]["code"], "TEST_AUTH_CODE")

    def test_never_needs_form_values_for_classification(self):
        result = classify_page(make_response(OIDC_RESPONSE))
        self.assertNotIn("TEST_AUTH_CODE", str(result))
        self.assertNotIn("TEST_STATE", str(result))
        self.assertNotIn("TEST_SESSION_STATE", str(result))


if __name__ == "__main__":
    unittest.main()
