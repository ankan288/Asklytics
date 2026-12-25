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
