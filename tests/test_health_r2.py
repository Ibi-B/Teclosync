import unittest
from unittest import mock
from teclosync.external_state import ExternalStateError
from teclosync.health.r2 import HealthStore

ENV = {"TECLOSYNC_S3_BUCKET": "b", "TECLOSYNC_S3_ENDPOINT": "https://example.invalid",
       "TECLOSYNC_S3_ACCESS_KEY_ID": "k", "TECLOSYNC_S3_SECRET_ACCESS_KEY": "s"}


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


def build(factory):
    client = FakeClient()
    with mock.patch("teclosync.external_state.boto3.client", return_value=client):
        return factory(), client


def from_env(**extra):
    return build(lambda: HealthStore.from_env({**ENV, **extra}))


class HealthStoreTests(unittest.TestCase):
    def test_exact_full_keys_with_default_prefix(self):
        s, c = from_env()
        s.put("incoming/a.txt", b"1")
        s.put("incoming/a.meta.json", b"{}")
        s.put("state/current.json", b"{}")
        s.put("processed/a.txt", b"1")
        s.put("rejected/b.txt", b"1")
        s.put("reports/r.json", b"{}")
        self.assertEqual(sorted(c.objects), [
            "telclosync/health/incoming/a.meta.json", "telclosync/health/incoming/a.txt",
            "telclosync/health/processed/a.txt", "telclosync/health/rejected/b.txt",
            "telclosync/health/reports/r.json", "telclosync/health/state/current.json"])

    def test_empty_whitespace_and_slash_prefix_fall_back_to_default(self):
        for value in ("", "   ", "/", " / "):
            s, c = from_env(TECLOSYNC_HEALTH_PREFIX=value)
            s.put("incoming/a.txt", b"1")
            self.assertEqual(list(c.objects), ["telclosync/health/incoming/a.txt"], repr(value))

    def test_explicit_prefix_is_used_once(self):
        s, c = from_env(TECLOSYNC_HEALTH_PREFIX="/custom/area/")
        s.put("incoming/a.txt", b"1")
        self.assertEqual(list(c.objects), ["custom/area/incoming/a.txt"])
        keys = s.list_keys("incoming")
        self.assertEqual(keys, ["incoming/a.txt"])
        self.assertEqual(s.get(keys[0]), b"1")

    def test_list_keys_roundtrip_into_get_move_delete(self):
        s, c = from_env()
        for name in ("a", "b"):
            s.put(f"incoming/{name}.txt", name.encode())
        s.put("other/c.txt", b"3")
        keys = s.list_keys("incoming")
        self.assertEqual(keys, ["incoming/a.txt", "incoming/b.txt"])
        self.assertTrue(s.move(keys[0], "processed/a.txt"))
        self.assertFalse(s.move("incoming/zzz.txt", "processed/z.txt"))
        s.delete(keys[1])
        self.assertEqual(s.get("processed/a.txt"), b"a")
        self.assertEqual(s.list_keys("incoming"), [])
        self.assertEqual(sorted(c.objects), ["telclosync/health/other/c.txt", "telclosync/health/processed/a.txt"])
        self.assertIsNone(s.get("incoming/a.txt"))

    def test_constructor_never_accepts_bucket_root(self):
        for value in ("", "  ", "/"):
            with self.assertRaises(ExternalStateError):
                build(lambda: HealthStore("b", "https://example.invalid", "k", "s", prefix=value))

    def test_prefix_may_not_overlap_production(self):
        for value in ("telclosync/state", "telclosync/state/health", "telclosync"):
            with self.assertRaises(ExternalStateError, msg=value):
                from_env(TECLOSYNC_HEALTH_PREFIX=value)
        with self.assertRaises(ExternalStateError):
            from_env(TECLOSYNC_HEALTH_PREFIX="prod/x", TECLOSYNC_S3_PREFIX="prod")

    def test_from_env_requires_all(self):
        with self.assertRaises(ExternalStateError):
            HealthStore.from_env({"TECLOSYNC_S3_BUCKET": "b"})


if __name__ == "__main__":
    unittest.main()
