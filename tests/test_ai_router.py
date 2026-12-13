import unittest

from ai_router import route_providers


class RouterTests(unittest.TestCase):
    def test_auto_mode_preserves_existing_online_first_default(self):
        self.assertEqual(route_providers(
            [{"role": "user", "content": "Привет"}], {"api_key": "test-key"}
        ), ("online", "local"))

    def test_no_online_key_uses_only_local(self):
        self.assertEqual(route_providers([], {"smart_routing_enabled": True}), ("local",))

    def test_privacy_sensitive_messages_stay_local_by_default(self):
        self.assertEqual(route_providers(
            [{"role": "user", "content": "Мой пароль: secret"}],
            {"api_key": "key", "smart_routing_enabled": True}
        ), ("local",))

    def test_cloud_fallback_for_private_content_requires_opt_in(self):
        self.assertEqual(route_providers(
            [{"role": "user", "content": "API_KEY=secret"}],
            {"api_key": "key", "smart_routing_enabled": True,
             "allow_sensitive_cloud_fallback": True}
        ), ("local", "online"))

    def test_local_preference_is_honored(self):
        self.assertEqual(route_providers(
            [{"role": "user", "content": "Напиши код"}],
            {"api_key": "key", "smart_routing_enabled": True,
             "smart_routing_preference": "local"}
        ), ("local", "online"))


if __name__ == "__main__":
    unittest.main()
