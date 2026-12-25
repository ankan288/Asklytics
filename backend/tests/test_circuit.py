from app.services.circuit import Circuit, CircuitOpen
import unittest


class TestCircuit(unittest.TestCase):
    def test_only_one_recovery_probe(self):
        now = [0]
        breaker = Circuit(2, 10, lambda: now[0])
        for _ in range(2):
            with self.assertRaises(ValueError), breaker.attempt():
                raise ValueError()
        with self.assertRaises(CircuitOpen), breaker.attempt():
            self.fail()
        now[0] = 10
        with breaker.attempt():
            with self.assertRaises(CircuitOpen), breaker.attempt():
                self.fail()
        with breaker.attempt():
            pass


    def test_open_gemini_falls_back_to_groq(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.services import gemini_service as service

        breaker = Circuit(1, 60)
        with self.assertRaises(ValueError), breaker.attempt():
            raise ValueError()
        settings = SimpleNamespace(gemini_api_key="test", groq_api_key="test")
        with patch.object(service, "_gemini", breaker), \
                patch.object(service, "get_settings", return_value=settings), \
                patch.object(service, "_call_groq", return_value="fallback"):
            self.assertEqual(service._call_llm("system", "message"), "fallback")
