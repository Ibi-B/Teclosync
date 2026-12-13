import unittest
from unittest import mock
from teclosync.health.r2 import HealthStore


class ClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeBody:
    def __init__(self, b): self.b = b
    def read(self): return self.b


class FakeClient:
    class exceptions:
        ClientError = ClientError

    def __init__(self): self.objects = {}
    def put_object(self, Bucket, Key, Body, **kw): self.objects[Key] = Body
    def get_object(self, Bucket, Key):
        if Key not in self.objects: raise ClientError("NoSuchKey")
        return {"Body": FakeBody(self.objects[Key])}
    def delete_object(self, Bucket, Key): self.objects.pop(Key, None)
    def get_paginator(self, name):
        outer = self
        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in sorted(outer.objects) if k.startswith(Prefix)]}
        return P()


def make(prefix="/pre/state/"):
    client = FakeClient()
    with mock.patch("teclosync.external_state.boto3.client", return_value=client):
        return HealthStore("b", "https://example.invalid", "k", "s", prefix=prefix), client


class HealthStoreTests(unittest.TestCase):
    def test_real_snapshotstore_init_and_prefix_applied_once(self):
        s, c = make()
        s.put("health/incoming/a.txt", b"1")
        self.assertEqual(list(c.objects), ["pre/state/health/incoming/a.txt"])
        keys = s.list_keys("health/incoming")
        self.assertEqual(keys, ["health/incoming/a.txt"])
        self.assertEqual(s.get(keys[0]), b"1")

    def test_list_keys_roundtrip_into_get_move_delete(self):
        s, c = make()
        for name in ("a", "b"):
            s.put(f"health/incoming/{name}.txt", name.encode())
        s.put("health/other/c.txt", b"3")
        keys = s.list_keys("health/incoming")
        self.assertEqual(keys, ["health/incoming/a.txt", "health/incoming/b.txt"])
        self.assertTrue(s.move(keys[0], "health/processed/a.txt"))
        self.assertFalse(s.move("health/incoming/zzz.txt", "health/processed/z.txt"))
        s.delete(keys[1])
        self.assertEqual(s.get("health/processed/a.txt"), b"a")
        self.assertEqual(s.list_keys("health/incoming"), [])
        self.assertTrue(all(k.startswith("pre/state/") and "pre/state/pre/state" not in k for k in c.objects))
        self.assertIsNone(s.get("health/incoming/a.txt"))

    def test_empty_prefix(self):
        s, c = make(prefix="")
        s.put("health/x.txt", b"1")
        self.assertEqual(list(c.objects), ["health/x.txt"])
        self.assertEqual(s.list_keys("health"), ["health/x.txt"])

    def test_from_env_requires_all(self):
        from teclosync.external_state import ExternalStateError
        with self.assertRaises(ExternalStateError):
            HealthStore.from_env({"TECLOSYNC_S3_BUCKET": "b"})


if __name__ == "__main__":
    unittest.main()
