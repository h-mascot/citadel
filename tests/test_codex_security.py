import unittest

from lmo.codex_security import (
    EncryptedSecretStore,
    EnrollmentDisabled,
    OAuthEnrollment,
    SecretStore,
)


class Cipher:
    def encrypt(self, value):
        import base64

        return b"encrypted:" + base64.b64encode(value.encode())

    def decrypt(self, value):
        import base64

        return base64.b64decode(value.decode().removeprefix("encrypted:")).decode()


class CodexSecurityTests(unittest.TestCase):
    def test_secret_store_never_persists_plaintext(self):
        backend = {}
        store = EncryptedSecretStore(backend, cipher=Cipher())
        store.put("profile-a", "TOKEN_SENTINEL")
        self.assertNotIn("TOKEN_SENTINEL", repr(backend))
        self.assertEqual(store.get("profile-a"), "TOKEN_SENTINEL")
        self.assertNotIn("TOKEN_SENTINEL", repr(store))

    def test_missing_enrollment_is_disabled_without_interactive_flow(self):
        flow = OAuthEnrollment()
        with self.assertRaises(EnrollmentDisabled):
            flow.begin("https://example.test/callback")

    def test_pkce_state_and_nonce_are_one_use(self):
        flow = OAuthEnrollment(enabled=True, random_bytes=lambda n: b"x" * n)
        request = flow.begin("https://example.test/callback")
        self.assertTrue(request.state)
        self.assertTrue(request.nonce)
        self.assertTrue(request.code_challenge)
        with self.assertRaises(ValueError):
            flow.complete("wrong-state", request.nonce, request.redirect_uri, "code")
        self.assertTrue(flow.complete(request.state, request.nonce, request.redirect_uri, "code"))
        with self.assertRaises(ValueError):
            flow.complete(request.state, request.nonce, request.redirect_uri, "code")

    def test_nonce_mismatch_does_not_consume_valid_pending_state(self):
        flow = OAuthEnrollment(enabled=True)
        request = flow.begin("https://example.test/callback")
        with self.assertRaises(ValueError):
            flow.complete(request.state, "wrong-nonce", request.redirect_uri, "opaque-code")
        self.assertTrue(flow.complete(request.state, request.nonce, request.redirect_uri, "opaque-code"))

    def test_redirect_uri_is_normalized_and_bound_to_state(self):
        flow = OAuthEnrollment(enabled=True)
        request = flow.begin("HTTPS://Example.Test/callback")
        self.assertEqual(request.redirect_uri, "https://example.test/callback")
        with self.assertRaises(ValueError):
            flow.complete(request.state, request.nonce, "https://other.test/callback", "code")
        self.assertTrue(flow.complete(request.state, request.nonce, request.redirect_uri, "code"))

    def test_redirect_uri_validation_rejects_userinfo_fragment_and_non_https(self):
        flow = OAuthEnrollment(enabled=True)
        for redirect_uri in (
            "http://example.test/callback",
            "https://user:pass@example.test/callback",
            "https://example.test/callback#fragment",
        ):
            with self.assertRaises(ValueError):
                flow.begin(redirect_uri)

    def test_secret_store_interface_does_not_expose_values(self):
        self.assertTrue(issubclass(EncryptedSecretStore, SecretStore))
        self.assertNotIn("token", repr(EncryptedSecretStore({}, cipher=Cipher())).lower())


if __name__ == "__main__":
    unittest.main()
