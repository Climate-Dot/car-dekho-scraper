import sys
import types
import unittest
from unittest import mock

import ingest_variant_specs


class FakeDriverError(Exception):
    pass


def fake_pyodbc(failures):
    """A pyodbc stand-in whose connect() fails `failures` times (database resuming) then succeeds."""
    module = types.SimpleNamespace(Error=FakeDriverError, calls=0)

    def connect(**kwargs):
        module.calls += 1
        if module.calls <= failures:
            raise FakeDriverError("Database is not currently available")
        return "connection"
    module.connect = connect
    return module


DB = {"server": "s", "database": "d", "username": "u", "password": "p"}


class ConnectTest(unittest.TestCase):
    def test_connect_waits_out_a_resuming_serverless_database(self):
        driver = fake_pyodbc(failures=2)
        with mock.patch.dict(sys.modules, {"pyodbc": driver}), mock.patch("time.sleep") as sleep:
            self.assertEqual(ingest_variant_specs.connect(DB), "connection")
        self.assertEqual(driver.calls, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_connect_gives_up_after_the_last_attempt(self):
        driver = fake_pyodbc(failures=10)
        with mock.patch.dict(sys.modules, {"pyodbc": driver}), mock.patch("time.sleep"):
            with self.assertRaises(FakeDriverError):
                ingest_variant_specs.connect(DB)
        self.assertEqual(driver.calls, ingest_variant_specs.CONNECT_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
