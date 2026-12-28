import hashlib, json, tempfile, unittest
from teclosync.health.batches import extract_urls, read_incoming
from teclosync.health.store import LocalStore

U1, U2, U3 = (f"http://h{i}.example:8444//get.php?username=u{i}&password=p{i}&type=m3u" for i in (1, 2, 3))


def put_batch(store, bid, lines):
    body = ("\n".join(lines) + "\n").encode()
    count = len([l for l in lines if l.strip() and not l.strip().startswith("#")])
    meta = {"schema": 1, "batchId": bid, "count": count, "sha256": hashlib.sha256(body).hexdigest()}
    store.put(f"incoming/{bid}.txt", body)
    store.put(f"incoming/{bid}.meta.json", json.dumps(meta).encode())


class ExtractUrlsTests(unittest.TestCase):
    def test_plain_markdown_angle_and_quoted(self):
        self.assertEqual(extract_urls(U1), [U1])
        self.assertEqual(extract_urls(f"[{U1}]({U1})"), [U1])
        self.assertEqual(extract_urls(f"<{U1}>"), [U1])
        self.assertEqual(extract_urls(f'"{U1}",'), [U1])
        self.assertEqual(extract_urls(f"[my list]({U1})"), [U1])

    def test_several_urls_in_one_line_in_order_without_duplicates(self):
        self.assertEqual(extract_urls(f"{U1} {U2} {U1}"), [U1, U2])

    def test_no_usable_url(self):
        for line in ("ftp://x.example/y", "[x](ftp://x.example/y)", "http://", "name|www.example.com", ""):
            self.assertEqual(extract_urls(line), [], line)


class BatchExtractionTests(unittest.TestCase):
    def _read(self, lines):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            put_batch(s, "x", lines)
            return read_incoming(s)

    def test_markdown_links_are_ingested_not_bad_lines(self):
        valid, invalid, _ = self._read([f"[{U1}]({U1})", f"<{U2}>", f'"{U3}",'])
        self.assertEqual(invalid, [])
        self.assertEqual((valid[0].urls, valid[0].bad_lines), ([U1, U2, U3], 0))

    def test_several_links_on_one_line_count_as_one_line(self):
        valid, invalid, _ = self._read([f"[{U1}]({U1}) [{U2}]({U2})"])
        self.assertEqual(invalid, [])
        self.assertEqual((valid[0].urls, valid[0].bad_lines), ([U1, U2], 0))

    def test_lines_without_usable_url_are_bad_lines(self):
        valid, invalid, _ = self._read(["ftp://x.example/y", "[x](ftp://x.example/y)", U1])
        self.assertEqual(invalid, [])
        self.assertEqual((valid[0].urls, valid[0].bad_lines), ([U1], 2))

    def test_source_indexes_reserve_slots_for_duplicates_and_invalid_lines(self):
        valid, invalid, _ = self._read([
            U1,
            U1,
            "ftp://x.example/not-a-playlist",
            f"{U2} {U3}",
        ])
        self.assertEqual(invalid, [])
        self.assertEqual(
            [(item.source_index, item.url, item.invalid_reason) for item in valid[0].items],
            [
                (1, U1, None),
                (2, U1, None),
                (3, None, "no_valid_url"),
                (4, U2, None),
                (5, U3, None),
            ],
        )

    def test_batch_with_more_than_reportable_index_items_is_rejected(self):
        line = " ".join(f"https://x.example/{i}" for i in range(10_001))
        valid, invalid, _ = self._read([line])
        self.assertEqual(valid, [])
        self.assertEqual(invalid, ["x"])

    def test_playlist_body_guard_still_wins(self):
        valid, invalid, _ = self._read(["#EXTM3U", f"[{U1}]({U1})"])
        self.assertEqual((valid, invalid), ([], ["x"]))

    def test_plain_comments_still_ignored(self):
        valid, invalid, _ = self._read(["# notes", f"[{U1}]({U1})"])
        self.assertEqual((invalid, valid[0].urls), ([], [U1]))


if __name__ == "__main__":
    unittest.main()
